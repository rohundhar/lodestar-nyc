"""Job types and the registry the Admin page renders.

# SPEC: these types sit in phase 8 of the spec's build order, but `setup/*.py` are
# JobSpec.run callables built in phase 2, so the types come first or they get written
# twice. The JOBS registry itself is filled in as each job's module lands.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel

JobStatus = Literal["queued", "running", "succeeded", "failed", "needs_manual", "cancelled"]


class JobLogLine(BaseModel):
    seq: int
    ts: datetime
    level: Literal["info", "warn", "error"]
    message: str


class JobRun(BaseModel):
    job_id: str
    name: str
    params: dict[str, Any] = {}
    status: JobStatus
    queued_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    summary: str | None = None          # e.g. "762 rows written to westegg_rents.csv"
    artifacts: list[str] = []           # files under data/jobs/<job_id>/
    error: str | None = None


class JobResult(BaseModel):
    status: JobStatus = "succeeded"
    summary: str = ""
    artifacts: list[str] = []


class JobContext(Protocol):
    """What a running job can do: log, check for cancellation, write artifacts."""

    job_id: str

    def log(self, message: str, level: Literal["info", "warn", "error"] = "info") -> None: ...
    def cancelled(self) -> bool: ...
    def artifact_dir(self) -> Path: ...


class JobSpec(BaseModel, arbitrary_types_allowed=True):
    name: str
    title: str
    description: str
    params_model: type[BaseModel]       # validates start_job params; rendered as a form
    destructive: bool = False
    run: Callable[[BaseModel, JobContext], JobResult]


class JobSpecView(BaseModel):
    """What the dashboard sees."""

    name: str
    title: str
    description: str
    params_schema: dict[str, Any]       # JSON schema of params_model
    destructive: bool


class NoParams(BaseModel):
    """For jobs that take no parameters."""


JOBS: dict[str, JobSpec] = {}


def register(spec: JobSpec) -> JobSpec:
    JOBS[spec.name] = spec
    return spec


def job_specs() -> list[JobSpecView]:
    return [
        JobSpecView(
            name=spec.name,
            title=spec.title,
            description=spec.description,
            params_schema=spec.params_model.model_json_schema(),
            destructive=spec.destructive,
        )
        for spec in JOBS.values()
    ]

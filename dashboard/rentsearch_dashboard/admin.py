"""Admin: run every job the project needs, watch its log, and move files in and out.

The page only ever queues a job and reads its status. The separate `rentsearch worker`
process does the work, so reloading this page cannot stop or corrupt a run.
"""

from __future__ import annotations

import os

import streamlit as st
from rentsearch import api
from rentsearch.api_models import ExportName

from . import components as ui

PASSCODE_KEY = "admin_unlocked"
EXPORT_NAMES: tuple[ExportName, ...] = (
    "listings", "violations", "places", "commutes", "runs", "llm_costs", "aliases",
)
UPLOADABLE = ("westegg_rents.csv", "neighborhood_aliases.csv")
STATUS_ICON = {
    "queued": "⏳", "running": "🔄", "succeeded": "✅",
    "failed": "❌", "needs_manual": "✋", "cancelled": "⚪",
}


def _unlock() -> bool:
    """Protection against accidents, not attackers -- it is a laptop, not a website."""
    expected = os.environ.get("ADMIN_PASSCODE", "").strip()
    if not expected:
        st.warning(
            "`ADMIN_PASSCODE` is not set in `.env`, so this page is open. "
            "Set one to avoid running a job by accident."
        )
        return True
    if st.session_state.get(PASSCODE_KEY):
        return True

    st.info("This page runs jobs that change data. Enter the admin passcode to continue.")
    given = st.text_input("Passcode", type="password")
    if given and given == expected:
        st.session_state[PASSCODE_KEY] = True
        st.rerun()
    elif given:
        st.error("That passcode does not match `ADMIN_PASSCODE`.")
    return False


def _job_form(spec) -> None:
    """A form built from the job's own JSON schema, so a new job needs no UI change."""
    schema = spec.params_schema or {}
    properties = schema.get("properties", {})

    with st.form(f"job-{spec.name}"):
        st.markdown(f"**{spec.title}**")
        st.caption(spec.description)

        values: dict[str, object] = {}
        for field, definition in properties.items():
            label = field.replace("_", " ").capitalize()
            help_text = definition.get("description")
            default = definition.get("default")
            kind = _schema_type(definition)

            if kind == "boolean":
                values[field] = st.checkbox(label, value=bool(default), help=help_text)
            elif kind == "integer":
                values[field] = st.number_input(
                    label, value=int(default) if default is not None else 0,
                    step=1, help=help_text,
                )
            elif definition.get("enum"):
                choices = list(definition["enum"])
                index = choices.index(default) if default in choices else 0
                values[field] = st.selectbox(label, choices, index=index, help=help_text)
            else:
                values[field] = st.text_input(
                    label, value="" if default is None else str(default), help=help_text
                )

        confirmed = True
        if spec.destructive:
            st.warning(f"This changes data. Type **{spec.name}** to confirm.")
            typed = st.text_input("Confirm", key=f"confirm-{spec.name}")
            confirmed = typed.strip() == spec.name

        if st.form_submit_button("Run", type="primary"):
            if not confirmed:
                st.error(f"Type {spec.name!r} to confirm before running this.")
                return
            _queue(spec.name, {k: v for k, v in values.items() if v != ""})


def _schema_type(definition: dict) -> str:
    """Pydantic writes optional fields as anyOf, so look inside."""
    if "type" in definition:
        return definition["type"]
    for option in definition.get("anyOf", []):
        if option.get("type") and option["type"] != "null":
            return option["type"]
    return "string"


def _queue(name: str, params: dict) -> None:
    try:
        job = api.start_job(name, params)
    except api.ApiError as exc:
        st.error(str(exc))
        return
    st.session_state["watching"] = job.job_id
    st.success(f"Queued **{name}** as `{job.job_id}`.")
    st.caption("The worker picks it up within a couple of seconds.")


def _watch(job_id: str, scope: str = "current") -> None:
    """`scope` keeps widget keys unique: this renders twice on the page, and Streamlit
    derives a widget ID from its arguments, so two copies would collide."""
    job = api.get_job(job_id)
    if job is None:
        st.warning("That job is no longer in the database.")
        return

    icon = STATUS_ICON.get(job.status, "")
    st.markdown(f"### {icon} {job.name} — `{job.status}`")
    if job.summary:
        st.markdown(job.summary)
    if job.error:
        st.error(job.error)

    if job.status in ("queued", "running"):
        columns = st.columns([1, 1, 4])
        if columns[0].button("Refresh", key=f"refresh-{scope}-{job_id}"):
            st.rerun()
        if columns[1].button("Cancel", key=f"cancel-{scope}-{job_id}"):
            api.cancel_job(job_id)
            st.rerun()
        if job.status == "queued":
            st.caption(
                "Still queued. Is the worker running? Start it with `make worker`, "
                "or `make worker-fake` for UI work."
            )

    lines = api.job_log(job_id)
    if lines:
        st.code(
            "\n".join(
                f"{line.ts:%H:%M:%S} {line.level:<5} {line.message}" for line in lines
            ),
            language="text",
        )

    for artifact in job.artifacts:
        try:
            content = api.read_artifact(job_id, artifact)
        except api.ApiError as exc:
            st.caption(f"{artifact}: {exc}")
            continue
        st.download_button(
            f"Download {artifact}", data=content, file_name=artifact,
            key=f"artifact-{scope}-{job_id}-{artifact}",
        )


def _datasets() -> None:
    st.subheader("Datasets")
    files = api.static_files()
    missing = [f.name for f in files if not f.exists]

    if missing:
        st.warning(
            f"{len(missing)} of {len(files)} datasets have not been built. "
            "Flood zones, rent stabilization and the price comparison stay blank "
            "until they are. The `setup_*` jobs build them (phase 2)."
        )

    st.dataframe(
        [
            {
                "File": f.name,
                "Status": "ok" if f.exists else "missing",
                "Rows": f.rows if f.rows is not None else "—",
                "Size": f"{f.bytes:,} bytes" if f.bytes else "—",
                "Built": ui.when(f.built_at),
            }
            for f in files
        ],
        width="stretch", hide_index=True,
    )

    for name in UPLOADABLE:
        with st.container(border=True):
            st.markdown(f"**{name}**")
            columns = st.columns([3, 2])
            with columns[0]:
                uploaded = st.file_uploader(
                    "Replace it", type="csv", key=f"upload-{name}",
                    label_visibility="collapsed",
                )
                if uploaded is not None and st.button("Upload", key=f"go-{name}"):
                    result = api.upload_static(name, uploaded.getvalue())
                    if result.ok:
                        st.success(f"Replaced {name} with {result.rows} row(s).")
                        if result.backup_path:
                            st.caption(f"The old file is kept at `{result.backup_path}`.")
                    else:
                        st.error(f"Rejected — {name} was left untouched.")
                        for problem in result.problems[:10]:
                            st.markdown(f"- {problem}")
            with columns[1]:
                try:
                    st.download_button(
                        "Download the current one", data=api.read_static(name),
                        file_name=name, key=f"download-{name}",
                    )
                except api.ApiError as exc:
                    st.caption(str(exc))

    if any(f.name == "westegg_rents.csv" and not f.exists for f in files):
        with st.expander("Capturing the rent heatmap by hand"):
            st.markdown(
                """
                `capture_westegg` tries to download the heatmap's data automatically. If
                it ends `needs_manual`, the map does not publish its numbers and they
                have to be read off it:

                1. Open the West Egg NYC rent heatmap.
                2. Switch to 1BR, then hover each labelled neighbourhood and record the
                   "Est. rent at cursor" figure.
                3. Repeat for 2BR and 3+BR.
                4. Build a CSV with the columns `neighborhood, area, bed_bucket,
                   rent_usd, statistic, period, captured_at, method` and upload it above.

                Values must fall inside the map legend ($1,800–$8,000+) and no
                neighbourhood/bucket pair may repeat — the upload is checked and a bad
                file is refused.
                """
            )


def _exports() -> None:
    st.subheader("Exports")
    st.caption("Built on demand from the database.")
    columns = st.columns(4)
    for index, name in enumerate(EXPORT_NAMES):
        try:
            content = api.export_csv(name)
        except Exception as exc:  # noqa: BLE001
            columns[index % 4].caption(f"{name}: {exc}")
            continue
        rows = max(0, content.decode().count("\n") - 1)
        columns[index % 4].download_button(
            f"{name} ({rows})", data=content, file_name=f"{name}.csv", key=f"export-{name}",
            width="stretch",
        )


def _history() -> None:
    st.subheader("Job history")
    jobs = api.list_jobs(limit=50)
    if not jobs:
        st.caption("No jobs have run yet.")
        return

    st.dataframe(
        [
            {
                "": STATUS_ICON.get(job.status, ""),
                "Job": job.name,
                "Status": job.status,
                "Queued": ui.when(job.queued_at),
                "Took": _duration(job),
                "Summary": job.summary or job.error or "",
                "id": job.job_id,
            }
            for job in jobs
        ],
        width="stretch", hide_index=True,
    )
    chosen = st.selectbox(
        "Show the log for", options=[job.job_id for job in jobs],
        format_func=lambda jid: f"{jid} · {next(j.name for j in jobs if j.job_id == jid)}",
    )
    if chosen:
        _watch(chosen, scope="history")


def _duration(job) -> str:
    if not job.started_at or not job.finished_at:
        return "—"
    seconds = (job.finished_at - job.started_at).total_seconds()
    return f"{seconds:.0f}s" if seconds < 90 else f"{seconds / 60:.1f}m"


def render() -> None:
    ui.page("Admin", icon="🛠️")
    if not _unlock():
        return

    ui.run_banner()
    st.divider()

    st.subheader("Jobs")
    specs = api.job_specs()
    tabs = st.tabs([spec.title for spec in specs])
    for tab, spec in zip(tabs, specs, strict=True):
        with tab:
            _job_form(spec)

    watching = st.session_state.get("watching")
    if watching:
        st.divider()
        _watch(watching)

    st.divider()
    _datasets()
    st.divider()
    _exports()
    st.divider()
    _history()

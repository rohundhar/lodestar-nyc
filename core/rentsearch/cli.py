"""rentsearch run | worker | setup <name> | rescan <id> | backfill-photos | doctor | demo-db
| export-db | import-db <file>"""

from __future__ import annotations

import argparse
import sys

from . import config

STATIC_FILES = (
    "flood_effective_2007.geojson",
    "flood_prelim_2015.geojson",
    "rent_stabilized.csv",
    "subway_stations.csv",
    "westegg_rents.csv",
    "neighborhood_aliases.csv",
)


ICON = {"ok": "ok ", "warn": "-- ", "fail": "FAIL", "skip": "-- "}


def cmd_doctor(args: argparse.Namespace) -> int:
    """Check secrets, the database, the datasets, Gmail and each API key."""
    from .doctor import run_checks

    report = run_checks(live=not getattr(args, "offline", False))

    group = None
    for check in report.checks:
        if check.group != group:
            group = check.group
            print(f"\n{group}")
        detail = f"  {check.detail}" if check.detail else ""
        print(f"  {ICON[check.level]} {check.name}{detail}")

    if report.failures:
        print(f"\n{len(report.failures)} problem(s):")
        for check in report.failures:
            print(f"  - {check.name}: {check.detail}")
        return 1
    print("\nall checks passed")
    return 0


def _print_run(summary) -> int:
    """Format a run summary for a terminal. Shared by the queued and --direct paths."""
    print(f"run {summary.run_id}: {summary.status}")
    for name, value in summary.counts.items():
        print(f"  {name:22} {value}")
    if summary.errors:
        print(f"\n  {len(summary.errors)} problem(s):")
        for problem in summary.errors[:20]:
            print(f"    - {problem}")
    return 0 if summary.status in ("ok", "partial") else 1


def cmd_run(args: argparse.Namespace) -> int:
    """One pipeline run, through the job queue so it can never overlap another.

    The 7:00 scheduled call runs exactly this, so a manual run and a scheduled one take
    the same path. `--direct` skips the queue, for debugging.
    """
    import asyncio
    import logging

    from .progress import ProgressPrinter, TidyLogHandler
    from .store import open_store

    printer = ProgressPrinter(force_plain=args.plain)

    # Route warnings through the printer so they do not land on top of the bar.
    handler = TidyLogHandler(printer)
    handler.setFormatter(logging.Formatter("  ! %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    root.handlers = [handler]

    def say(message: str) -> None:
        printer.clear()
        print(message, file=sys.stderr, flush=True)

    try:
        if not args.direct:
            from .models import now_nyc
            from .worker import run_now_and_wait

            asked_at = now_nyc()
            code = run_now_and_wait(on_progress=printer, on_message=say)
            printer.finish()
            with open_store(readonly=True) as store:
                latest = store.latest_run()
            # Only this run's summary: if the job died before starting one, the latest
            # run is an old one, and printing it would pass it off as today's.
            if latest is not None and latest.started_at >= asked_at:
                _print_run(latest)
            return code

        from .orchestrator import run

        summary = asyncio.run(run(on_progress=printer))
        printer.finish()
        return _print_run(summary)
    finally:
        printer.clear()


def cmd_worker(args: argparse.Namespace) -> int:
    """Run queued jobs, one at a time, until interrupted."""
    import logging

    from .worker import serve

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s"
    )
    done = serve(fake=args.fake, once=args.once)
    if done < 0:
        return 1
    print(f"ran {done} job(s)")
    return 0


def cmd_demo_db(_args: argparse.Namespace) -> int:
    """Seed data/demo.db so the dashboard can be used with no API keys."""
    from .demo import build

    path, count = build()
    print(f"wrote {path} with {count} listing(s)")
    print("\nTo open the dashboard on it:\n  make dashboard-demo")
    return 0


def cmd_destination(args: argparse.Namespace) -> int:
    """List, add or remove a commute destination.

    The dashboard's Settings page is the intended home for this (phase 9); until it
    exists, this is how the pipeline learns where you commute to.
    """
    import asyncio

    from .config import load_config
    from .geo.geocode import geocode_address
    from .models import Destination, now_nyc
    from .store import open_store

    with open_store() as store:
        if args.action == "list":
            saved = store.destinations()
            if not saved:
                print("no destinations yet; add one with:")
                print('  ./rentsearch destination add "Campus" "2960 Broadway, New York, NY"')
                return 0
            for dest in saved:
                print(f"  #{dest.destination_id}  {dest.name:16} {dest.address}")
            return 0

        if args.action == "remove":
            store.delete_destination(args.destination_id)
            print(f"removed destination #{args.destination_id}")
            return 0

        # add
        limit = load_config().commute.max_destinations
        existing = store.destinations()
        replacing = next((d for d in existing if d.name == args.name), None)
        if replacing is None and len(existing) >= limit:
            print(
                f"already at the {limit}-destination limit; remove one first:\n"
                f"  ./rentsearch destination remove <id>",
                file=sys.stderr,
            )
            return 1

        where = asyncio.run(geocode_address(args.address, store=store))
        if where is None:
            # A destination we cannot geocode is refused rather than stored half-built.
            print(
                f"could not find {args.address!r} in New York City.\n"
                f"Try a fuller address, e.g. \"2960 Broadway, New York, NY 10027\".",
                file=sys.stderr,
            )
            return 1

        saved = store.save_destination(
            Destination(
                destination_id=replacing.destination_id if replacing else 0,
                name=args.name,
                address=args.address,
                lat=where.lat,
                lng=where.lng,
                updated_at=now_nyc(),
            )
        )
        verb = "updated" if replacing else "added"
        print(f"{verb} #{saved.destination_id} {saved.name}: {where.formatted_address}")
        print("Commute times appear after the next run.")
        return 0


def cmd_rescan(args: argparse.Namespace) -> int:
    """Re-run scans for one listing, ignoring every cache."""
    import asyncio

    from .orchestrator import run

    summary = asyncio.run(
        run(
            bypass={"building", "environment", "commute"},
            only_listing_ids=[args.listing_id],
        )
    )
    print(f"rescan {summary.run_id}: {summary.status} ({summary.counts.get('scanned', 0)} scanned)")
    return 0 if summary.status in ("ok", "partial") else 1


def cmd_backfill_photos(args: argparse.Namespace) -> int:
    """Find cover photos for listings stored before photos were kept. Free: no Claude."""
    import asyncio

    from .orchestrator import backfill_photos
    from .store import open_store

    with open_store() as store:
        checked, changed = asyncio.run(backfill_photos(store, refresh=args.refresh))
    print(f"checked {checked} listing(s); {changed} photo(s) set or changed")
    return 0


def _mb(size_bytes: int) -> str:
    return f"{size_bytes / 1_000_000:.1f} MB"


def cmd_export_db(args: argparse.Namespace) -> int:
    """Snapshot the database to one file, to carry to another machine."""
    from .db_export import export_db

    try:
        copy = export_db(args.output)
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"exported {copy.listings} listing(s) to {copy.path} ({_mb(copy.size_bytes)})")
    print("\nOn the other machine, after cloning, `make setup` and copying .env:")
    print("  ./rentsearch import-db <path-to-this-file>")
    return 0


def cmd_import_db(args: argparse.Namespace) -> int:
    """Install a file made by export-db as this machine's database."""
    from .db_import import import_db

    try:
        copy = import_db(args.file)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"imported {copy.listings} listing(s) into {copy.path} ({_mb(copy.size_bytes)})")
    if copy.backup:
        print(f"the previous database was kept as {copy.backup}")
    print("Restart the dashboard if it is open, so it reads the new file.")
    return 0


def _not_yet(phase: str):
    def run(args: argparse.Namespace) -> int:
        print(f"`rentsearch {args.command}` arrives in {phase}.", file=sys.stderr)
        return 2

    return run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rentsearch", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="check secrets, APIs and static files")
    doctor.add_argument("--offline", action="store_true",
                        help="skip the checks that need the network")
    doctor.set_defaults(func=cmd_doctor)
    run_cmd = sub.add_parser("run", help="one pipeline run")
    run_cmd.add_argument("--direct", action="store_true",
                         help="bypass the job queue (debugging; can overlap a scheduled run)")
    run_cmd.add_argument("--plain", action="store_true",
                         help="one line per phase instead of a live bar")
    run_cmd.set_defaults(func=cmd_run)
    worker = sub.add_parser("worker", help="run queued jobs")
    worker.add_argument("--fake", action="store_true",
                        help="complete jobs instantly with canned results (for UI work)")
    worker.add_argument("--once", action="store_true",
                        help="drain whatever is queued, then exit")
    worker.set_defaults(func=cmd_worker)

    sub.add_parser("demo-db", help="seed data/demo.db").set_defaults(func=cmd_demo_db)

    export = sub.add_parser(
        "export-db", help="snapshot the database to one file, for another machine"
    )
    export.add_argument(
        "-o", "--output", default=None,
        help="file or directory to write (default: data/exports/rentsearch-<time>.db)",
    )
    export.set_defaults(func=cmd_export_db)
    import_cmd = sub.add_parser(
        "import-db", help="replace the database with an export-db file (old one is kept)"
    )
    import_cmd.add_argument("file", help="a .db file written by export-db")
    import_cmd.set_defaults(func=cmd_import_db)

    setup = sub.add_parser("setup", help="build a static dataset")
    setup.add_argument("name", choices=["flood", "rent_stab", "subway", "westegg"])
    setup.set_defaults(func=_not_yet("phase 2"))

    destination = sub.add_parser("destination", help="manage commute destinations")
    dest_sub = destination.add_subparsers(dest="action", required=True)
    dest_sub.add_parser("list", help="show saved destinations")
    dest_add = dest_sub.add_parser("add", help="add or update a destination")
    dest_add.add_argument("name", help='a short label, e.g. "Campus"')
    dest_add.add_argument("address", help="a full NYC address; it is geocoded on save")
    dest_rm = dest_sub.add_parser("remove", help="remove a destination")
    dest_rm.add_argument("destination_id", type=int)
    destination.set_defaults(func=cmd_destination)

    photos = sub.add_parser(
        "backfill-photos", help="give listings stored before photos their cover photo"
    )
    photos.add_argument(
        "--refresh", action="store_true", help="recompute every listing's photo, not just missing ones"
    )
    photos.set_defaults(func=cmd_backfill_photos)

    rescan = sub.add_parser("rescan", help="re-run scans for a listing, ignoring caches")
    rescan.add_argument("listing_id")
    rescan.set_defaults(func=cmd_rescan)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

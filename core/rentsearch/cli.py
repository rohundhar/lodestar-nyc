"""rentsearch run | worker | setup <name> | rescan <id> | doctor | demo-db"""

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


def cmd_doctor(_args: argparse.Namespace) -> int:
    """Check secrets, the database and the static datasets."""
    from .models import to_nyc
    from .store import open_store

    paths = config.paths()
    secrets = config.load_secrets()
    problems: list[str] = []

    print("secrets")
    missing = secrets.missing()
    for name in (
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "ANTHROPIC_API_KEY",
        "GOOGLE_MAPS_API_KEY",
        "ADMIN_PASSCODE",
        "NYC_OPENDATA_APP_TOKEN",
    ):
        value = getattr(secrets, name.lower(), None)
        optional = name in ("NYC_OPENDATA_APP_TOKEN", "ADMIN_PASSCODE")
        mark = "ok " if value else ("-- " if optional else "MISSING")
        print(f"  {mark} {name}")
    problems += [f"{name} is not set" for name in missing]

    print(f"\ndatabase\n  {paths.db}")
    try:
        with open_store() as store:
            run = store.latest_run()
            print(f"  ok  schema reachable; last run: {run.run_id if run else 'none yet'}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"database: {exc}")
        print(f"  FAILED {exc}")

    print(f"\nstatic datasets\n  {paths.static}")
    for name in STATIC_FILES:
        path = paths.static / name
        if path.exists():
            built = to_nyc(
                __import__("datetime").datetime.fromtimestamp(path.stat().st_mtime)
            )
            print(f"  ok  {name} ({path.stat().st_size:,} bytes, built {built:%Y-%m-%d %H:%M})")
        else:
            problems.append(f"{name} is missing (run: rentsearch setup)")
            print(f"  --  {name} missing")

    # Live API probes land with their tools; see cmd_doctor in each tool's phase.
    if problems:
        print(f"\n{len(problems)} problem(s):")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("\nall checks passed")
    return 0


def cmd_run(_args: argparse.Namespace) -> int:
    """One pipeline run."""
    import asyncio

    from .orchestrator import run

    summary = asyncio.run(run())
    print(f"run {summary.run_id}: {summary.status}")
    for name, value in summary.counts.items():
        print(f"  {name:22} {value}")
    if summary.errors:
        print(f"\n  {len(summary.errors)} problem(s):")
        for problem in summary.errors[:20]:
            print(f"    - {problem}")
    return 0 if summary.status in ("ok", "partial") else 1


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


def _not_yet(phase: str):
    def run(args: argparse.Namespace) -> int:
        print(f"`rentsearch {args.command}` arrives in {phase}.", file=sys.stderr)
        return 2

    return run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rentsearch", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check secrets, APIs and static files").set_defaults(
        func=cmd_doctor
    )
    sub.add_parser("run", help="one pipeline run").set_defaults(func=cmd_run)
    sub.add_parser("worker", help="run queued jobs").set_defaults(func=_not_yet("phase 8"))
    sub.add_parser("demo-db", help="seed data/demo.db").set_defaults(func=_not_yet("phase 8"))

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

    rescan = sub.add_parser("rescan", help="re-run scans for a listing, ignoring caches")
    rescan.add_argument("listing_id")
    rescan.set_defaults(func=cmd_rescan)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

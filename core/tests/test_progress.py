"""Progress rendering: a live bar on a terminal, plain lines in a log."""

from __future__ import annotations

import io
import logging

import pytest

from rentsearch.orchestrator import Progress
from rentsearch.progress import ProgressPrinter, TidyLogHandler


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def tty() -> FakeTTY:
    return FakeTTY()


def frames(stream: io.StringIO) -> list[str]:
    return [f.rstrip() for f in stream.getvalue().split("\r") if f.strip()]


def printer(stream: io.StringIO, **kwargs) -> ProgressPrinter:
    p = ProgressPrinter(stream=stream, **kwargs)
    p._last_draw = 0.0
    return p


def show(p: ProgressPrinter, progress: Progress) -> None:
    p._last_draw = 0.0  # defeat redraw coalescing, which is a timing concern
    p(progress)


# ---------- the fraction ----------


@pytest.mark.parametrize(
    "done,total,expected",
    [(0, 10, 0.0), (5, 10, 0.5), (10, 10, 1.0), (11, 10, 1.0), (3, 0, None), (3, None, None)],
)
def test_fraction(done, total, expected):
    assert Progress("x", done, total).fraction == expected


# ---------- terminal mode ----------


def test_a_phase_with_a_total_draws_a_bar(tty: FakeTTY):
    p = printer(tty)
    show(p, Progress("Researching listings", 15, 60))
    line = frames(tty)[-1]
    assert "Researching listings" in line
    assert "15/60" in line
    assert "█" in line and "░" in line


def test_the_bar_fills_as_work_completes(tty: FakeTTY):
    p = printer(tty)
    for done in (0, 30, 60):
        show(p, Progress("Researching listings", done, 60))
    first, middle, last = frames(tty)
    assert first.count("█") == 0
    assert 0 < middle.count("█") < last.count("█")
    assert last.count("░") == 0


def test_a_phase_with_no_total_still_reports(tty: FakeTTY):
    p = printer(tty)
    show(p, Progress("Checking for new mail", note="connecting to Gmail"))
    line = frames(tty)[-1]
    assert "Checking for new mail" in line
    assert "connecting to Gmail" in line
    assert "█" not in line, "no bar without a total"


def test_nothing_to_do_is_said_rather_than_shown_as_an_empty_bar(tty: FakeTTY):
    p = printer(tty)
    show(p, Progress("Reading alerts", 0, 0))
    assert "nothing to do" in frames(tty)[-1]


def test_every_frame_is_one_line_rewritten_in_place(tty: FakeTTY):
    p = printer(tty)
    for done in range(5):
        show(p, Progress("Researching listings", done, 5))
    assert "\n" not in tty.getvalue(), "a terminal gets carriage returns, not new lines"
    assert tty.getvalue().count("\r") >= 5


def test_a_shorter_line_is_padded_over_the_longer_one_before_it(tty: FakeTTY):
    """Without padding, the tail of a long phase name survives under a short one."""
    p = printer(tty)
    show(p, Progress("Researching listings", 1, 60, "flood, violations, places, commute"))
    show(p, Progress("Saving"))
    last = tty.getvalue().split("\r")[-1]
    assert "violations" not in last


def test_elapsed_time_is_shown_and_switches_to_minutes(tty: FakeTTY):
    import time

    p = printer(tty)
    show(p, Progress("Reading alerts", 1, 2))
    assert "s  " in frames(tty)[-1] or frames(tty)[-1].endswith("s")

    p.started = time.monotonic() - 125
    show(p, Progress("Reading alerts", 2, 2))
    assert "2m05s" in frames(tty)[-1]


def test_clear_blanks_the_line(tty: FakeTTY):
    p = printer(tty)
    show(p, Progress("Researching listings", 1, 60))
    p.clear()
    assert tty.getvalue().endswith("\r")


def test_finish_prints_a_closing_message_on_its_own_line(tty: FakeTTY):
    p = printer(tty)
    show(p, Progress("Saving"))
    p.finish("done")
    assert tty.getvalue().rstrip().endswith("done")


# ---------- log mode ----------


def test_a_log_gets_one_plain_line_per_phase():
    plain = io.StringIO()
    p = ProgressPrinter(stream=plain)
    for done in range(4):
        p(Progress("Reading alerts", done, 4))
    p(Progress("Merging duplicates"))

    lines = plain.getvalue().splitlines()
    assert "\r" not in plain.getvalue(), "a log must not be full of carriage returns"
    assert len(lines) == 2, "one line per phase, not per item"
    assert "Reading alerts (4 item(s))" in lines[0]
    assert "Merging duplicates" in lines[1]


def test_force_plain_makes_a_terminal_behave_like_a_log(tty: FakeTTY):
    p = ProgressPrinter(stream=tty, force_plain=True)
    p(Progress("Reading alerts", 1, 4))
    assert "\r" not in tty.getvalue()


# ---------- log records do not land on the bar ----------


def test_a_warning_clears_the_progress_line_first(tty: FakeTTY, capsys):
    p = printer(tty)
    show(p, Progress("Researching listings", 10, 60))

    handler = TidyLogHandler(p)
    handler.setFormatter(logging.Formatter("  ! %(message)s"))
    logger = logging.getLogger("test-progress")
    logger.handlers = [handler]
    logger.propagate = False
    logger.warning("hpd: 503 from Socrata")

    assert tty.getvalue().endswith("\r"), "the bar was blanked before the warning"
    assert "hpd: 503 from Socrata" in capsys.readouterr().err


def test_a_broken_formatter_never_breaks_the_run(tty: FakeTTY):
    handler = TidyLogHandler(printer(tty))
    handler.setFormatter(logging.Formatter("%(nonexistent)s"))
    logger = logging.getLogger("test-progress-bad")
    logger.handlers = [handler]
    logger.propagate = False
    logger.warning("anything")  # must not raise

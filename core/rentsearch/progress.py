"""Render a run's progress in a terminal.

A run is concurrent, so this cannot be a single marching bar: within a phase, listings
finish in whatever order their APIs answer. What it can honestly show is which phase is
running and how many items in it are done — which is the question someone staring at a
quiet terminal actually has.

Two modes:
  * a terminal gets one line, rewritten in place, with a bar;
  * anything else (a launchd log, a pipe) gets one plain line per phase, because a log
    full of carriage returns is unreadable.
"""

from __future__ import annotations

import logging
import shutil
import sys
import time
from typing import TextIO

from .orchestrator import Progress

BAR_WIDTH = 24
FILLED, EMPTY = "█", "░"
# Don't redraw faster than the eye can read.
MIN_REDRAW_S = 0.08


class ProgressPrinter:
    """Call it with a Progress. Call `finish()` when the run ends."""

    def __init__(self, stream: TextIO | None = None, force_plain: bool = False):
        self.stream = stream or sys.stderr
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)()) and not force_plain
        self.started = time.monotonic()
        self._phase: str | None = None
        self._last_draw = 0.0
        self._width = 0

    # ---------- the hook ----------

    def __call__(self, progress: Progress) -> None:
        if self.tty:
            self._draw(progress)
        else:
            self._log(progress)

    def _log(self, progress: Progress) -> None:
        """One line per phase, for a log file."""
        if progress.phase == self._phase:
            return
        self._phase = progress.phase
        detail = f" ({progress.total} item(s))" if progress.total else ""
        print(f"[{self._elapsed()}] {progress.phase}{detail}", file=self.stream, flush=True)

    def _draw(self, progress: Progress) -> None:
        new_phase = progress.phase != self._phase
        if not new_phase and time.monotonic() - self._last_draw < MIN_REDRAW_S:
            # Still coalesce, unless this is the phase's final item.
            if not (progress.total and progress.done >= progress.total):
                return
        self._last_draw = time.monotonic()
        self._phase = progress.phase
        self.write(self._line(progress))

    def _line(self, progress: Progress) -> str:
        parts = [f"{progress.phase}"]
        fraction = progress.fraction
        if fraction is not None:
            filled = int(round(fraction * BAR_WIDTH))
            bar = FILLED * filled + EMPTY * (BAR_WIDTH - filled)
            parts.append(f"{bar} {progress.done}/{progress.total}")
        elif progress.total == 0:
            parts.append("nothing to do")
        if progress.note:
            parts.append(f"· {progress.note}")
        parts.append(f"· {self._elapsed()}")
        return "  ".join(parts)

    def _elapsed(self) -> str:
        seconds = int(time.monotonic() - self.started)
        if seconds < 60:
            return f"{seconds}s"
        return f"{seconds // 60}m{seconds % 60:02d}s"

    # ---------- terminal plumbing ----------

    def write(self, line: str) -> None:
        """Replace the current line, padding over whatever was longer before it."""
        if not self.tty:
            print(line, file=self.stream, flush=True)
            return
        columns = shutil.get_terminal_size((100, 24)).columns
        text = line[: max(20, columns - 1)]
        padding = " " * max(0, self._width - len(text))
        self.stream.write(f"\r{text}{padding}")
        self.stream.flush()
        self._width = len(text)

    def clear(self) -> None:
        """Blank the line, so a log record or the final summary starts clean."""
        if self.tty and self._width:
            self.stream.write("\r" + " " * self._width + "\r")
            self.stream.flush()
            self._width = 0

    def finish(self, message: str | None = None) -> None:
        self.clear()
        if message:
            print(message, file=self.stream, flush=True)


class TidyLogHandler(logging.Handler):
    """Log records that do not land on top of the progress line.

    Warnings during a run are the useful ones, and without this they would be written
    into the middle of the bar.
    """

    def __init__(self, printer: ProgressPrinter):
        super().__init__()
        self.printer = printer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:  # noqa: BLE001 - logging must never break the run
            return
        self.printer.clear()
        print(message, file=sys.stderr, flush=True)

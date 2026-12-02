"""Live terminal progress for long-running builds — dependency-free ANSI.

Renders a single self-updating line: a braille spinner, the real job phase
(queued/building/flashing), a rotating silly quip, and an mm:ss stopwatch.
Falls back to plain phase-change lines when stdout isn't a TTY (pipes, CI).
"""

from __future__ import annotations

import contextlib
import signal
import sys
import threading
import time
from typing import TextIO

# ── ANSI ─────────────────────────────────────────────────────────────────────
_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_CLEAR_LINE = "\r\033[K"

# ── animation tuning ─────────────────────────────────────────────────────────
_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_FPS = 12.5            # spinner frame advances every ~0.08s
_QUIP_PERIOD = 3.0    # seconds each quip stays up
_SHIMMER_SPEED = 7.0  # rainbow colour steps per second on the quip

# A smooth loop around the 256-colour cube (red→orange→yellow→green→cyan→blue
# →magenta→red). The quip text slowly cycles through these for a silly shimmer.
_RAINBOW = (
    196, 202, 208, 214, 220, 226, 190, 154, 118, 82,
    46, 47, 48, 49, 50, 51, 45, 39, 33, 27,
    21, 57, 93, 129, 165, 201, 200, 199, 198, 197,
)


def _rainbow_code(step: int) -> int:
    """256-colour code for the given shimmer step (wraps around the loop)."""
    return _RAINBOW[step % len(_RAINBOW)]

_QUIPS = (
    "bribing the place-and-route gods",
    "convincing electrons to cooperate",
    "routing nets through lower Manhattan",
    "negotiating with timing constraints",
    "teaching sand to think",
    "aligning the lookup tables",
    "untangling combinational logic",
    "warming up the flip-flops",
    "consulting the timing oracle",
    "reticulating splines",
)


def _fmt_clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m:02d}:{s:02d}"


class BuildProgress:
    """Drives the live build line. Call ``update(status)`` often; then
    ``finish()`` on success or ``abort()`` before raising on failure.

    It never names a board: the server picks one once the build finishes, and
    which one it is stays the server's business.

    ``flash_only``: the bitstream was built on this machine and uploaded, so
    the job only flashes it.
    """

    def __init__(
        self, name: str, stream: TextIO | None = None, *, flash_only: bool = False
    ) -> None:
        self.name = name
        self.flash_only = flash_only
        self.stream = stream or sys.stdout
        self.color = self.stream.isatty()
        self.start = time.monotonic()
        self._last_status: str | None = None

    def _c(self, text: str, *codes: str) -> str:
        if not self.color:
            return text
        return "".join(codes) + text + _RESET

    def _phase(self, status: str) -> str:
        """Human phase label for a raw job status, given what's known so far.

        ``running`` covers both the build and the flash onto a board (only
        the flash, for a bitstream built here).
        """
        if status == "running":
            return "flashing" if self.flash_only else "building and flashing"
        return status

    def _shimmer(self, text: str, elapsed: float) -> str:
        """Wrap text in a slowly-cycling 256-colour code for a silly shimmer."""
        code = _rainbow_code(int(elapsed * _SHIMMER_SPEED))
        return f"\033[1m\033[38;5;{code}m{text}{_RESET}"

    def update(self, status: str, *_: object) -> None:
        elapsed = time.monotonic() - self.start
        if not self.color:
            # Non-TTY: emit one line per phase change, no animation.
            if status != self._last_status:
                self._last_status = status
                self.stream.write(f"[mrg] {self._phase(status)}...\n")
                self.stream.flush()
            return

        frame = _FRAMES[int(elapsed * _FPS) % len(_FRAMES)]
        quip = _QUIPS[int(elapsed / _QUIP_PERIOD) % len(_QUIPS)]
        line = (
            f"{_CLEAR_LINE}"
            f"{self._c(frame, _CYAN, _BOLD)} "
            f"{self._c(self._phase(status), _BOLD)} "
            f"{self._c(f'· {self.name} · ', _DIM)}"
            f"{self._shimmer(quip + '…', elapsed)} "
            f"{self._c(_fmt_clock(elapsed), _YELLOW)}"
        )
        self.stream.write(line)
        self.stream.flush()

    def finish(self, *_: object, session: str | None = None) -> None:
        """The "ready" line; ``session`` adds the session id's first 8
        characters (as ``mrg status`` shows it)."""
        elapsed = time.monotonic() - self.start
        if self.color:
            self.stream.write(_CLEAR_LINE)
        mark = self._c("✓", _GREEN, _BOLD)
        tail = f"· {self.name} · {elapsed:.1f}s"
        if session:
            tail += f" · session {session[:8]}"
        self.stream.write(f"{mark} {self._c('ready', _BOLD)} {self._c(tail, _DIM)}\n")
        self.stream.flush()

    def abort(self) -> None:
        """Clear the live line so a following error/traceback prints cleanly."""
        if self.color:
            self.stream.write(_CLEAR_LINE)
            self.stream.flush()


def note(msg: str, stream: TextIO | None = None) -> None:
    """Print a dim one-off status note in the same house style."""
    stream = stream or sys.stdout
    text = f"\033[2m[mrg] {msg}\033[0m" if stream.isatty() else f"[mrg] {msg}"
    print(text, file=stream)


def _fmt_bytes(n: int) -> str:
    gb = n / 1e9
    return f"{gb:.1f} GB" if gb >= 1 else f"{n / 1e6:.0f} MB"


class PullProgress:
    """Shown while ``docker pull`` downloads an image (nothing if it doesn't).

    Creating it prints a note naming the image and, when known, its download
    size; ``update(done, total)`` redraws a live layer count on a TTY (silent
    otherwise); ``finish()`` prints how long it took.
    """

    def __init__(
        self, image: str, size_bytes: int | None = None,
        stream: TextIO | None = None,
    ) -> None:
        self.image = image
        self.stream = stream or sys.stdout
        self.color = self.stream.isatty()
        self.start = time.monotonic()
        self.done = 0
        self.total = 0
        size = f" (~{_fmt_bytes(size_bytes)} compressed)" if size_bytes else ""
        note(
            f"pulling the build image {image}{size}; later builds reuse it",
            stream=self.stream,
        )

    def _c(self, text: str, *codes: str) -> str:
        if not self.color:
            return text
        return "".join(codes) + text + _RESET

    def update(self, done: int, total: int) -> None:
        self.done, self.total = done, total
        self.tick()

    def tick(self) -> None:
        if not self.color:
            return
        elapsed = time.monotonic() - self.start
        frame = _FRAMES[int(elapsed * _FPS) % len(_FRAMES)]
        layers = f"{self.done}/{self.total} layers" if self.total else "starting"
        self.stream.write(
            f"{_CLEAR_LINE}{self._c(frame, _CYAN, _BOLD)} "
            f"{self._c('pulling build image', _BOLD)} "
            f"{self._c(f'· {layers} · ', _DIM)}"
            f"{self._c(_fmt_clock(elapsed), _YELLOW)}"
        )
        self.stream.flush()

    def finish(self) -> None:
        elapsed = time.monotonic() - self.start
        if self.color:
            self.stream.write(_CLEAR_LINE)
        mark = self._c("✓", _GREEN, _BOLD)
        self.stream.write(
            f"{mark} {self._c('pulled', _BOLD)} "
            f"{self._c(f'· {self.image} · {elapsed:.0f}s', _DIM)}\n"
        )
        self.stream.flush()

    def abort(self) -> None:
        if self.color:
            self.stream.write(_CLEAR_LINE)
            self.stream.flush()


@contextlib.contextmanager
def sigint_shielded():
    """Ignore Ctrl-C for the duration (main thread only), so a second press
    cannot abort a cleanup step (a cancel or release request, removing a
    build container) halfway."""
    orig = None
    if threading.current_thread() is threading.main_thread():
        try:
            orig = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        except (ValueError, TypeError):
            orig = None
    try:
        yield
    finally:
        if orig is not None:
            signal.signal(signal.SIGINT, orig)

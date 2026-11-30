import time
from contextlib import contextmanager
from typing import Any, Iterator

from rich.console import Console


class ProgressReporter:
    """Unified elapsed-time progress logger, TTY spinner, and timing tracker."""

    def __init__(
        self,
        console: Console | None = None,
        *,
        quiet: bool = False,
        verbose: bool = False,
    ) -> None:
        self.console = console or Console()
        self.quiet = quiet
        self.verbose = verbose
        self.started_at = time.monotonic()
        self.timings: dict[str, float] = {}

    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    def reset_timer(self) -> None:
        self.started_at = time.monotonic()
        self.timings.clear()

    def _prefix(self) -> str:
        return f"[dim][+{self.elapsed():5.1f}s][/dim]"

    def info(self, message: str) -> None:
        if self.quiet:
            return
        self.console.print(f"  {self._prefix()} {message}")

    def detail(self, message: str) -> None:
        if self.quiet or not self.verbose:
            return
        self.console.print(f"  {self._prefix()} [dim]{message}[/dim]")

    def warn(self, message: str) -> None:
        if self.quiet:
            return
        self.console.print(f"  {self._prefix()} [yellow][WARN][/yellow] {message}")

    @contextmanager
    def status(self, message: str) -> Iterator[Any]:
        """Display a live spinner in interactive TTYs or an immediate timestamped line otherwise."""
        if self.quiet:
            yield None
            return

        if self.console.is_terminal:
            with self.console.status(f"[cyan]{message}[/cyan]", spinner="dots") as st:
                yield st
        else:
            self.info(message)
            yield None

    def update_status(self, handle: Any, message: str, *, log_non_tty: bool = False) -> None:
        if self.quiet:
            return
        if handle is not None:
            handle.update(f"[cyan]{message}[/cyan]")
        elif log_non_tty:
            self.info(message)

    def record_timing(self, bucket: str, seconds: float) -> None:
        self.timings[bucket] = self.timings.get(bucket, 0.0) + max(0.0, seconds)

    def format_timing_summary(self) -> str:
        total = self.elapsed()
        order = [
            ("schedule_llm", "Schedule"),
            ("stage1_llm", "Stage 1 LLM"),
            ("tools", "Tools"),
            ("stage2_llm", "Stage 2 JSON"),
            ("render", "Render"),
        ]
        parts = [
            f"{label}: {self.timings[key]:.1f}s"
            for key, label in order
            if key in self.timings and self.timings[key] > 0.0
        ]
        for key, value in self.timings.items():
            if key not in {k for k, _ in order} and value > 0.0:
                parts.append(f"{key}: {value:.1f}s")
        breakdown = " · ".join(parts) if parts else "no timed stages"
        return f"Completed in {total:.1f}s ({breakdown})"

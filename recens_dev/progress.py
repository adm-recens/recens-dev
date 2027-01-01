from __future__ import annotations

import shutil
import sys
import time
from typing import List, Optional, TextIO

from . import eventlog

_CURRENT: Optional["Progress"] = None


class Progress:
    def __init__(
        self,
        steps: List[str],
        *,
        past: str = "recens started",
        stream: Optional[TextIO] = None,
        interactive: Optional[bool] = None,
    ) -> None:
        self.steps = list(steps)
        self.total = len(self.steps)
        self.past_text = past
        self.current_text = self.steps[0] if self.steps else "Starting"
        self.next_text = self.steps[1] if len(self.steps) > 1 else "Completing"
        self.index = -1
        self.stream = stream or sys.stderr
        if interactive is None:
            interactive = bool(getattr(self.stream, "isatty", lambda: False)())
        self.interactive = bool(interactive)
        self.started = False
        self.finished = False
        self._rendered = False
        self._step_started = 0.0
        self._step_name: Optional[str] = None

    def _width(self) -> int:
        if not self.interactive:
            return 200
        try:
            return max(40, shutil.get_terminal_size((100, 24)).columns - 1)
        except OSError:
            return 99

    def _fit(self, line: str) -> str:
        width = self._width()
        if len(line) <= width:
            return line
        if width <= 3:
            return line[:width]
        return line[: width - 3] + "..."

    def _lines(self) -> List[str]:
        return [
            self._fit(f"1. Done -- {self.past_text}"),
            self._fit(f"2. Now  -- {self.current_text}"),
            self._fit(f"3. Next -- {self.next_text}"),
        ]

    def _render_block(self) -> None:
        lines = self._lines()
        if self.interactive:
            if self._rendered:
                self.stream.write("\x1b[3A")
            for line in lines:
                self.stream.write("\x1b[2K\r" + line + "\n")
            self.stream.flush()
            self._rendered = True
        else:
            for line in lines:
                self.stream.write(line + "\n")
            self.stream.flush()

    def _set_current(self) -> None:
        global _CURRENT
        _CURRENT = self

    def begin(self, index: int, text: Optional[str] = None) -> None:
        if self.finished:
            return
        if self.started and self.index >= 0:
            self._finish_step()
        self._set_current()
        self.started = True
        self.index = index
        if text is not None:
            self.current_text = text
        elif index < len(self.steps):
            self.current_text = self.steps[index]
        if index + 1 < len(self.steps):
            self.next_text = self.steps[index + 1]
        else:
            self.next_text = "Completing"
        self._step_started = time.monotonic()
        self._step_name = self.current_text
        if not self.interactive:
            prefix = f"{index + 1}/{self.total}" if self.total else "-"
            self.stream.write(f"{prefix} {self.current_text}\n")
            self.stream.flush()
        else:
            self._render_block()
        eventlog.emit(
            "step.start",
            message=self.current_text,
            status="running",
            data={"step": index + 1, "total": self.total},
        )

    def detail(self, text: str) -> None:
        if self.finished or not text or text == self.current_text:
            return
        self.current_text = text
        if self.interactive:
            self._render_block()
        eventlog.emit(
            "step.detail",
            message=text,
            data={"step": (self.index + 1) if self.index >= 0 else 0, "total": self.total},
        )

    def _finish_step(self) -> None:
        if self._step_name is None:
            return
        elapsed = (time.monotonic() - self._step_started) * 1000.0
        eventlog.emit(
            "step.end",
            status="ok",
            message=self._step_name,
            duration_ms=elapsed,
            data={"step": self.index + 1, "total": self.total},
        )
        self.past_text = self.current_text
        self._step_name = None

    def complete(self, done_text: str, now_text: str, next_option: str) -> None:
        if self.finished:
            return
        if self._step_name is not None:
            self._finish_step()
        self.past_text = done_text
        self.current_text = now_text
        self.next_text = next_option
        self.finished = True
        self._render_block()
        eventlog.emit(
            "step.end",
            status="ok",
            message=done_text,
            data={"step": self.total, "total": self.total, "final": True},
        )

    def fail(self, next_option: str) -> None:
        if self.finished:
            return
        elapsed = (time.monotonic() - self._step_started) * 1000.0
        self.current_text = f"{self.current_text} -- FAILED"
        self.next_text = next_option
        self.finished = True
        eventlog.emit(
            "step.fail",
            level="error",
            status="failed",
            message=self.current_text,
            duration_ms=elapsed,
            data={"step": (self.index + 1) if self.index >= 0 else 0, "total": self.total},
        )
        self._render_block()


def current() -> Optional[Progress]:
    return _CURRENT


def clear() -> None:
    global _CURRENT
    _CURRENT = None

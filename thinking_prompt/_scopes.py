"""
Input scopes (internal).

A scope is a target's lifetime for input: entered, available, unavailable,
exited. Scopes nest: the chain, kept in a context variable, runs from the
outermost to the innermost, and tasks started inside a scope inherit it.
This module is internal and not exported from the package.
"""
from __future__ import annotations

import asyncio
import contextvars
import enum
from collections.abc import Callable
from typing import TypeVar

from prompt_toolkit.keys import Keys

T = TypeVar("T")
S = TypeVar("S", bound="Scope")

# A dialog takes no key until it has been drawn, nor while the typing going
# on when it opened goes on: keys under this many seconds apart. Nobody
# answers what they haven't seen (an approval opening as the user types on
# would take a Space or Enter). The first key after a pause goes through.
_SETTLE_SECONDS = 0.4

# Keys a dialog lets through while it settles: Ctrl+C stops the query (and the
# dialog with it), the rest aren't typing.
_PASSED_KEYS = frozenset({
    Keys.ControlC, Keys.SIGINT, Keys.CPRResponse,
    Keys.Vt100MouseEvent, Keys.WindowsMouseEvent,
})

# Keys that move the cursor or the focus and answer nothing: a dialog lets
# them through once drawn, while the typing goes on too, so the focus is
# where the user put it when a key that answers comes after a pause.
_MOVING_KEYS = frozenset({
    Keys.Up, Keys.Down, Keys.Left, Keys.Right, Keys.Home, Keys.End,
    Keys.PageUp, Keys.PageDown, Keys.Tab, Keys.BackTab,
})

# Keys that, read with an Escape before them, make an Alt key, not typing:
# xterm sends Alt+arrow as one sequence, read as Escape and the arrow.
# Escape and a letter may be typing right after an Escape (the terminal
# holds a lone Escape 0.5 s, and keys typed meanwhile come with it): that
# stays Escape, the safe answer.
_ALT_KEYS = frozenset({
    Keys.Up, Keys.Down, Keys.Left, Keys.Right, Keys.Home, Keys.End,
    Keys.PageUp, Keys.PageDown, Keys.Delete, Keys.Insert,
})

_SUBMIT_KEYS = frozenset({Keys.ControlM, Keys.ControlJ})  # prompt_toolkit turns c-j into Enter


class State(enum.IntEnum):
    ENTERED = 0
    AVAILABLE = 1
    UNAVAILABLE = 2
    EXITED = 3


class QuietTimer:
    """Calls on_quiet once no restart() has come for _SETTLE_SECONDS."""

    def __init__(
        self,
        on_quiet: Callable[[], None],
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._on_quiet = on_quiet
        self._loop = loop
        self._handle: asyncio.TimerHandle | None = None

    @property
    def running(self) -> bool:
        return self._handle is not None

    def restart(self) -> None:
        self.cancel()
        # The quiet time is read here, each time, so a test can change it.
        if _SETTLE_SECONDS <= 0:
            self._on_quiet()
            return
        loop = self._loop or asyncio.get_running_loop()
        self._handle = loop.call_later(_SETTLE_SECONDS, self._fire)

    def cancel(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _fire(self) -> None:
        self._handle = None
        self._on_quiet()


class Scope:
    """A target's lifetime for input. Subclasses extend exit() to cancel
    their timers."""

    def __init__(self, owner: Scope | None = None) -> None:
        self.owner = owner
        self.state = State.ENTERED

    @property
    def is_open(self) -> bool:
        return self.state in (State.ENTERED, State.AVAILABLE)

    def exit(self) -> None:
        self.state = State.EXITED


_CHAIN: contextvars.ContextVar[tuple[Scope, ...]] = contextvars.ContextVar(
    "thinking_prompt_scopes", default=())


def chain() -> tuple[Scope, ...]:
    return _CHAIN.get()


def innermost(kind: type[S]) -> S | None:
    for scope in reversed(chain()):
        if isinstance(scope, kind):
            return scope
    return None


def context_in(scope: Scope) -> contextvars.Context:
    """A copy of the current context with scope pushed onto its chain."""
    ctx = contextvars.copy_context()
    ctx.run(_CHAIN.set, _CHAIN.get() + (scope,))
    return ctx


def call_in(scope: Scope, fn: Callable[[], T]) -> T:
    return context_in(scope).run(fn)

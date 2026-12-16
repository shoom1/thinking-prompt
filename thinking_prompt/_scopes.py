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
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys

if TYPE_CHECKING:
    from prompt_toolkit.application import Application
    from prompt_toolkit.input import Input

    from .dialog import Dialog

T = TypeVar("T")
S = TypeVar("S", bound="Scope")

# The quiet time: a dialog takes no key until it has been drawn, and then
# none that answers it until this many seconds have passed with no key read.
# Nobody answers what they haven't seen (an approval opening as the user
# types on would take a Space or Enter).
_SETTLE_SECONDS = 0.4

# The clock's tick. A key the input held is judged pressed ttimeoutlen
# before it's delivered: the input's wait before it lets the key go. But
# asyncio runs a timer up to a tick early, so that wait can end a tick
# short. On Windows with Python 3.10-3.12 the tick is 15.625 ms
# (GetTickCount64): an Escape read with the dialog's draw was judged
# pressed before it, and dropped. A held key's press time allows for one
# tick: the clock's own resolution, not a timing setting.
_CLOCK_TICK = time.get_clock_info("monotonic").resolution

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


def innermost_opening_of(dialog: Dialog) -> Opening | None:
    """The innermost opening of ``dialog`` in the chain, if any."""
    for scope in reversed(chain()):
        if isinstance(scope, Opening) and scope.dialog is dialog:
            return scope
    return None


class Opening(Scope):
    """One show_dialog(). Entered when it claims the slot; available once
    it has been drawn as itself and the quiet time has then passed with no
    key read, and entered again when a notice is drawn in its place (the
    terminal shrank) or a field edit in it ends; unavailable once its
    result is set (a button, Escape, set_result(), EOFError, a cancel);
    exited when the manager frees its slot, before the dialog is taken
    down."""

    def __init__(
        self,
        dialog: Dialog,
        owner: Scope | None,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        super().__init__(owner)
        self.dialog = dialog
        self.future: asyncio.Future[Any] = loop.create_future()
        self.future.add_done_callback(self._result_set)
        self._timer = QuietTimer(self._quiet, loop)
        # The last render drew it as itself; and some render did.
        self.shown = False
        self.ever_shown = False
        # When a notice began standing in for it (None: none does).
        self.notice_since: float | None = None
        self.available_since: float | None = None
        # A field edit in it is on top (follow_edit).
        self.editing = False

    def drawn(self, itself: bool) -> None:
        """After each render while it's open. Its first draw as itself
        starts the quiet time. A render that drew something else in its
        place (a box's "Terminal too small" notice, prompt_toolkit's "Window
        too small") isn't its draw: the notice's time is kept, from its
        first render on, and a dialog drawn before drops back to not shown
        (only Escape gets through); it settles anew at its next draw as
        itself."""
        if not self.is_open:
            return
        if itself:
            self.notice_since = None
            if not self.shown:
                self.shown = self.ever_shown = True
                self._timer.restart()
            return
        if self.notice_since is None:
            self.notice_since = time.monotonic()
        if self.shown or self.state is State.AVAILABLE:
            self.shown = False
            self.state = State.ENTERED
            self.available_since = None
            self._timer.cancel()

    def key_read(self) -> None:
        """A key read while it settles (dropped or let through): the quiet
        time starts again."""
        if self.state is State.ENTERED and self.shown:
            self._timer.restart()

    def follow_edit(self) -> None:
        """Follow its dialog's field edit (on top, the key gate lets its
        keys through): after each key, after each draw, and before the gate
        decides a key. Once the edit ends, it settles again. An Escape ends
        an edit when prompt_toolkit's wait for an Alt key's rest is over,
        with no after_key_press: the draw that shows the edit gone notices
        it, or a key read before that draw (read with the Escape)."""
        editing = self.dialog._is_editing()
        if self.editing and not editing:
            self.edit_ended()
        self.editing = editing

    def edit_ended(self) -> None:
        """A field edit in it has ended (Enter kept it, Escape dropped it):
        it settles again. A key pressed meanwhile, a second Escape, an
        Enter too many, answered what wasn't on screen."""
        if self.is_open and self.shown:
            self.state = State.ENTERED
            self.available_since = None
            self._timer.restart()

    def answer(self, value: Any) -> None:
        """Set its result, while it's open. Unavailable at once: a key read
        in the same turn (two Enters in one read) sees it, where the
        future's callbacks wait for the next turn."""
        if self.is_open and not self.future.done():
            self.future.set_result(value)
            self._result_set(self.future)

    def exit(self) -> None:
        super().exit()
        self._timer.cancel()

    def _quiet(self) -> None:
        if self.state is State.ENTERED and self.shown:
            self.state = State.AVAILABLE
            self.available_since = time.monotonic()

    def _result_set(self, _future: object) -> None:
        if self.state is not State.EXITED:
            self.state = State.UNAVAILABLE
        self._timer.cancel()


class PromptScope(Scope):
    """The prompt's hold after a dialog above it exits. It starts available.
    When a dialog exits it starts its phases over: entered, then available
    once a key other than Enter is typed, or the quiet time passes with no
    key. Typing and moving keys always go through; only Enter waits, so an
    Enter tapped twice to answer a dialog doesn't send the draft under it."""

    def __init__(self) -> None:
        super().__init__()
        self.state = State.AVAILABLE
        self._timer = QuietTimer(self._quiet)

    @property
    def is_available(self) -> bool:
        return self.state is State.AVAILABLE

    def reenter(self) -> None:
        """A dialog above the prompt has exited."""
        if self.state is State.EXITED:
            return
        self.state = State.ENTERED
        self._timer.restart()

    def key_typed(self, *, submits: bool) -> None:
        """A key read at the prompt: an Enter (``submits``) restarts the
        quiet time, any other key ends the hold."""
        if self.state is not State.ENTERED:
            return
        if submits:
            self._timer.restart()
        else:
            self.state = State.AVAILABLE
            self._timer.cancel()

    def exit(self) -> None:
        super().exit()
        self._timer.cancel()

    def _quiet(self) -> None:
        if self.state is State.ENTERED:
            self.state = State.AVAILABLE


class KeyGate:
    """Whether the key being read is dropped: the filter of the session's
    eager Keys.Any binding. Each show re-adds that binding last within
    app.key_bindings: eager, it outranks every non-eager binding and the
    app's other Keys.Any bindings. An eager binding on a named key still
    outranks it (prompt_toolkit ranks Keys.Any bindings below named ones),
    and so does a focused widget's eager Keys.Any binding (the focused
    widget's bindings come after the app's). Each key is decided once, as
    the first key of a sequence, from the scope on top of the screen."""

    def __init__(
        self,
        app: Application[Any],
        top: Callable[[], Scope | None],
    ) -> None:
        self._app = app
        self._top = top
        # The key last decided and the decision: the filter is asked
        # several times per key.
        self._decided: tuple[KeyPress, bool] | None = None
        self._dropped_tails: list[KeyPress] = []
        # The keys the input held, from its last flush (watch); the
        # flush_keys watch() gave the input, and the one of its own it had.
        self._held_keys: list[KeyPress] = []
        self._flush_keys: Callable[[], list[KeyPress]] | None = None
        self._own_flush_keys: Callable[[], list[KeyPress]] | None = None

    def drops(self) -> bool:
        processor = self._app.key_processor
        if len(processor.key_buffer) != 1:
            return False  # the rest of a sequence whose first key was delivered
        head = processor.key_buffer[0]
        if self._decided is not None and self._decided[0] is head:
            return self._decided[1]
        top = self._top()
        if isinstance(top, Opening):
            # Before the read time is taken: a key read before the draw that
            # shows an edit gone (an Escape ended it on the wait for an Alt
            # key's rest) finds the edit ended, and is judged against the
            # settling that end starts, not an availability set after it
            # was read (at once, under a quiet time of 0).
            top.follow_edit()
        drop = self._decide(head, self._tail(head, processor), time.monotonic())
        self._decided = (head, drop)
        return drop

    def forget(self) -> None:
        """Clear the decisions: a dialog opens or closes."""
        self._decided = None
        self._dropped_tails = []

    def watch(self, inp: Input) -> None:
        """Keep the keys ``inp`` held, from each flush, for the session's
        run. A key the input holds (a lone Escape: it may start a sequence,
        and the terminal sends the rest at once) comes ttimeoutlen after
        it was pressed, through Input.flush_keys() in
        Application.flush_input; any other comes as it's read. Each flush
        replaces the keys kept."""
        flush_keys = inp.flush_keys

        def flushing() -> list[KeyPress]:
            keys = flush_keys()
            self._held_keys = list(keys)
            return keys

        self._own_flush_keys = vars(inp).get("flush_keys")
        inp.flush_keys = flushing  # type: ignore[method-assign]
        self._flush_keys = flushing

    def unwatch(self, inp: Input) -> None:
        """Leave ``inp`` as it was before watch()."""
        if self._flush_keys is not None and vars(inp).get("flush_keys") is self._flush_keys:
            if self._own_flush_keys is None:
                del inp.flush_keys
            else:
                inp.flush_keys = self._own_flush_keys  # type: ignore[method-assign]
        self._flush_keys = self._own_flush_keys = None
        self._held_keys = []

    def _tail(self, head: KeyPress, processor: Any) -> KeyPress | None:
        """The key read with an Escape (an Alt key): the next one queued,
        which prompt_toolkit parsed with it. Dropping the Escape alone left
        the arrow to move the focus."""
        if head.key != Keys.Escape or not processor.input_queue:
            return None
        following: KeyPress = processor.input_queue[0]
        return None if following.key in _PASSED_KEYS else following

    def _held(self, head: KeyPress, processor: Any) -> bool:
        """Whether the input held ``head``: only a lone Escape is held. It
        came from the last flush (a Windows pipe's flush returns keys not
        read yet too: they weren't held), or with a key that isn't typing
        after it (vt100 reads a held Escape and a cursor reply together)."""
        if head.key != Keys.Escape:
            return False
        if any(head is key for key in self._held_keys):
            return True
        queue = processor.input_queue
        return bool(queue) and queue[0].key in _PASSED_KEYS

    def _decide(self, head: KeyPress, tail: KeyPress | None, now: float) -> bool:
        if any(head is t for t in self._dropped_tails):  # G6: the rest of a dropped Alt key
            self._dropped_tails = [t for t in self._dropped_tails if t is not head]
            return True
        if head.key in _PASSED_KEYS:  # G1: Ctrl+C, and what isn't typing
            return False
        # G4: when it was pressed. A key the input held came ttimeoutlen
        # late, give or take the clock's tick (_CLOCK_TICK).
        held = self._held(head, self._app.key_processor)
        pressed = now - self._app.ttimeoutlen + _CLOCK_TICK if held else now
        top = self._top()
        drop = False
        if isinstance(top, Opening):
            drop = self._at_dialog(top, head, pressed)
        elif isinstance(top, PromptScope):
            # G9: the prompt never drops typing; an Enter (or an Alt+Enter,
            # read with its Escape) doesn't end its hold.
            top.key_typed(submits=head.key in _SUBMIT_KEYS
                          or (tail is not None and tail.key in _SUBMIT_KEYS))
        if drop and tail is not None:  # G6: dropped whole
            self._dropped_tails.append(tail)
        return drop

    def _at_dialog(self, opening: Opening, head: KeyPress, pressed: float) -> bool:
        if not opening.is_open:
            # G5: its result is set and the cleanup hasn't run: it takes
            # no key, a moving one included.
            return True
        if not opening.shown:
            # G3: not drawn as itself. Not drawn yet, every key is typing
            # going on; under a notice (a box's "Terminal too small", or
            # prompt_toolkit's "Window too small"), a key answers what isn't
            # on screen. Only Escape gets through: pressed since the notice
            # was drawn, on a dialog that takes it.
            return not (
                head.key == Keys.Escape
                and opening.dialog.escapable
                and opening.notice_since is not None
                and pressed >= opening.notice_since
            )
        if opening.editing:
            # A field edit is on top: its keys are its own (Escape ends it).
            return False
        if opening.state is State.AVAILABLE:
            # G4: a key pressed before it became available (a second Escape
            # the input held while the first one ended an edit) answers
            # what wasn't on screen.
            since = opening.available_since
            return since is not None and pressed < since
        # G3: drawn and settling. Each key read restarts the quiet time;
        # the keys that move go through.
        opening.key_read()
        return head.key not in _MOVING_KEYS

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

from .rows import RowControl

if TYPE_CHECKING:
    from prompt_toolkit.application import Application

    from .dialog import Dialog

T = TypeVar("T")
S = TypeVar("S", bound="Scope")

# The quiet time: a dialog takes no key until it has been drawn, and then
# none that answers it until this many seconds have passed with no key read.
# Nobody answers what they haven't seen (an approval opening as the user
# types on would take a Space or Enter).
_SETTLE_SECONDS = 0.4

# How long the terminal holds a lone Escape (the app's ttimeoutlen, 0.5 s)
# while a dialog is open (DialogManager.show): an Escape may start an
# escape sequence, whose rest the terminal sends at once. Held 0.5 s, the
# dialog saw no key meanwhile: its quiet time went on, and the Escape was
# judged when the next key let it go. At a dialog it's a key like any
# other, read this soon after it's pressed, and the quiet time sees it. A
# sequence split more than 0.05 s apart (a laggy link) reads as Escape and
# text: at a dialog, Escape is the safe answer.
_DIALOG_TTIMEOUTLEN = 0.05

# Keys that are never typing: they reach their binding at any time (G1), at
# a dialog that settles too.
_PASSED_KEYS = frozenset({Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent})

# Ctrl+C, and SIGINT: how it comes while the session prints (the terminal in
# cooked mode). At the prompt it stops the query and isn't typing; at a
# dialog it closes the dialog as Escape does, so it waits as Escape does.
# Never the rest of an Alt key (G6): no key sends Escape and Ctrl+C.
_CTRL_C_KEYS = frozenset({Keys.ControlC, Keys.SIGINT})

# Keys that move the cursor or the focus and answer nothing: a dialog lets
# them through once drawn, while the typing goes on too, so the focus is
# where the user put it when a key that answers comes after a pause. Not
# one that changes the focused field's value (FieldControl.value_keys: a
# checkbox's Left and Right).
_MOVING_KEYS = frozenset({
    Keys.Up, Keys.Down, Keys.Left, Keys.Right, Keys.Home, Keys.End,
    Keys.PageUp, Keys.PageDown, Keys.Tab, Keys.BackTab,
})

# Keys that, read with an Escape before them, make an Alt key, not typing:
# xterm sends Alt+arrow as one sequence, read as Escape and the arrow.
# Escape and a letter may be typing right after an Escape (the terminal
# holds a lone Escape for the app's ttimeoutlen, _DIALOG_TTIMEOUTLEN while
# a dialog is open, and keys typed meanwhile come with it): that stays
# Escape, the safe answer.
_ALT_KEYS = frozenset({
    Keys.Up, Keys.Down, Keys.Left, Keys.Right, Keys.Home, Keys.End,
    Keys.PageUp, Keys.PageDown, Keys.Delete, Keys.Insert,
})

_SUBMIT_KEYS = frozenset({Keys.ControlM, Keys.ControlJ})  # prompt_toolkit turns c-j into Enter

# The keys that run an inline dialog's numbered actions (RowNavigator).
_ACTION_KEYS = frozenset("123456789")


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

    def __init__(self) -> None:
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


def context_without_scopes() -> contextvars.Context:
    """A copy of the current context with an empty chain."""
    ctx = contextvars.copy_context()
    ctx.run(_CHAIN.set, ())
    return ctx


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
    terminal shrank) or an Escape pressed while it settled is read once
    it's available (settle_again); unavailable once its result is set (a
    button, Escape, Ctrl+C, set_result(), EOFError, a cancel); exited when
    the manager frees its slot, before the dialog is taken down. For the
    quiet time after a field edit in it ends, an Escape or a Ctrl+C waits,
    and inline a digit that runs a numbered action (edit_just_ended)."""

    def __init__(
        self,
        dialog: Dialog,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        super().__init__()
        self.dialog = dialog
        self.future: asyncio.Future[Any] = loop.create_future()
        self.future.add_done_callback(self._result_set)
        self._timer = QuietTimer(self._quiet, loop)
        # The last render drew it as itself; and some render did.
        self.shown = False
        self.ever_shown = False
        # A notice stands in for it: the last render drew one in its place.
        self.notice_shown = False
        # A field edit in it is on top (follow_edit); when the last one
        # ended (None: none has).
        self.editing = False
        self.edit_ended_at: float | None = None
        # When it last became available (time.monotonic()).
        self.available_at = 0.0

    @property
    def is_open(self) -> bool:
        # Closed once its future is done, whoever did it: a cancel of its
        # awaiter (session.exit(), a task cancelled elsewhere) cancels the
        # future at once, and the callback that marks it unavailable waits
        # for the next loop turn. A key read in that turn found it open
        # (and pressed a button).
        return super().is_open and not self.future.done()

    def drawn(self, itself: bool) -> None:
        """After each render while it's open. Its first draw as itself
        starts the quiet time. A render that drew something else in its
        place (a box's "Terminal too small" notice, prompt_toolkit's "Window
        too small") isn't its draw: a notice is shown, and a dialog drawn
        before drops back to not shown (only Escape and Ctrl+C get
        through); it settles anew at its next draw as itself."""
        if not self.is_open:
            return
        if itself:
            self.notice_shown = False
            if not self.shown:
                self.shown = self.ever_shown = True
                self._timer.restart()
            return
        self.notice_shown = True
        if self.shown or self.state is State.AVAILABLE:
            self.shown = False
            self.state = State.ENTERED
            self._timer.cancel()

    def key_read(self) -> None:
        """A key read while it settles (dropped or let through): the quiet
        time starts again."""
        if self.state is State.ENTERED and self.shown:
            self._timer.restart()

    def follow_edit(self) -> None:
        """Follow its dialog's field edit (on top, the key gate lets its
        keys through): after each key, after each draw, and before the gate
        decides a key. An Escape ends an edit when prompt_toolkit's wait
        for an Alt key's rest is over, with no after_key_press: the draw
        that shows the edit gone notices it, or a key read before that draw
        (read with the Escape)."""
        editing = self.dialog._is_editing()
        if self.editing and not editing:
            self.edit_ended()
        self.editing = editing

    def edit_ended(self) -> None:
        """A field edit in it has ended (Enter kept it, Escape or Ctrl+C
        dropped it). Its state stays: the keys that move, type or edit
        again go on, so a form is filled at a normal pace. Only the keys
        that would close it wait, for the quiet time from now
        (edit_just_ended): an Escape or a Ctrl+C (a second one pressed
        before the user saw the first one end the edit would close the
        dialog, the form's edits with it) and, inline, a digit that runs a
        numbered action (typed on as if still editing, it ran 1. Save). (A
        second Enter only edits the field again.)"""
        if self.is_open:
            self.edit_ended_at = time.monotonic()

    def edit_just_ended(self) -> bool:
        """Whether the quiet time since the last field edit ended hasn't
        passed: an Escape or a Ctrl+C, or an inline dialog's action digit,
        read now is dropped. Counted from the edit's end alone: a key
        dropped meanwhile doesn't extend it, so Escape pressed again and
        again still closes the dialog."""
        ended = self.edit_ended_at
        # The quiet time is read here, each time, so a test can change it.
        return ended is not None and time.monotonic() - ended < _SETTLE_SECONDS

    def answer(self, value: Any) -> None:
        """Set its result, while it's open. Unavailable at once: a key read
        in the same turn (two Enters in one read) sees it, where the
        future's callbacks wait for the next turn."""
        if self.is_open:
            self.future.set_result(value)
            self._result_set(self.future)

    def exit(self) -> None:
        super().exit()
        self._timer.cancel()

    def settle_again(self) -> None:
        """Back to settling, the quiet time from now: a key pressed before
        it was available was read after."""
        if self.state is State.AVAILABLE:
            self.state = State.ENTERED
            self._timer.restart()

    def _quiet(self) -> None:
        if self.state is State.ENTERED and self.shown:
            self.state = State.AVAILABLE
            self.available_at = time.monotonic()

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

    def drops(self) -> bool:
        processor = self._app.key_processor
        if len(processor.key_buffer) != 1:
            return False  # the rest of a sequence whose first key was delivered
        head = processor.key_buffer[0]
        if self._decided is not None and self._decided[0] is head:
            return self._decided[1]
        top = self._top()
        if isinstance(top, Opening):
            # A key read before the draw that shows an edit gone (an Escape
            # ended it on the wait for an Alt key's rest) finds the edit
            # ended: a second Escape is judged as one soon after that end.
            top.follow_edit()
        drop = self._decide(head, self._tail(head, processor))
        self._decided = (head, drop)
        return drop

    def forget(self) -> None:
        """Clear the decisions: a dialog opens or closes."""
        self._decided = None
        self._dropped_tails = []

    def _tail(self, head: KeyPress, processor: Any) -> KeyPress | None:
        """The key read with an Escape (an Alt key): the next one queued,
        which prompt_toolkit parsed with it. Dropping the Escape alone left
        the arrow to move the focus. Never a key that isn't typing, nor a
        Ctrl+C: under the notice of a dialog that ignores Escape, the
        Escape is dropped, and the Ctrl+C read with it still closes it."""
        if head.key != Keys.Escape or not processor.input_queue:
            return None
        following: KeyPress = processor.input_queue[0]
        if following.key in _PASSED_KEYS or following.key in _CTRL_C_KEYS:
            return None
        return following

    def _decide(self, head: KeyPress, tail: KeyPress | None) -> bool:
        if any(head is t for t in self._dropped_tails):  # G6: the rest of a dropped Alt key
            self._dropped_tails = [t for t in self._dropped_tails if t is not head]
            return True
        top = self._top()
        if head.key in _PASSED_KEYS:  # G1: what isn't typing
            return False
        if head.key in _CTRL_C_KEYS and not isinstance(top, Opening):
            # G1: Ctrl+C at the prompt stops the query. It isn't typing: an
            # Enter after it still waits (G9).
            return False
        # G4: a key is judged when it's read. The terminal holds a lone
        # Escape the app's ttimeoutlen (it may start a sequence); while a
        # dialog is open that's _DIALOG_TTIMEOUTLEN (DialogManager.show),
        # so it's read as soon as any other key would be.
        drop = False
        if isinstance(top, Opening):
            drop = self._at_dialog(top, head)
        elif isinstance(top, PromptScope):
            # G9: the prompt never drops typing; an Enter (or an Alt+Enter,
            # read with its Escape) doesn't end its hold.
            top.key_typed(submits=head.key in _SUBMIT_KEYS
                          or (tail is not None and tail.key in _SUBMIT_KEYS))
        if drop and tail is not None:  # G6: dropped whole
            self._dropped_tails.append(tail)
        return drop

    def _at_dialog(self, opening: Opening, head: KeyPress) -> bool:
        if not opening.is_open:
            # G5: its result is set and the cleanup hasn't run: it takes
            # no key, a moving one included.
            return True
        if not opening.shown:
            # G3: not drawn as itself. Not drawn yet, every key is typing
            # going on; under a notice (a box's "Terminal too small", or
            # prompt_toolkit's "Window too small"), a key answers what isn't
            # on screen. Only the keys that leave it get through, read under
            # the notice: Escape on a dialog that takes it, and Ctrl+C.
            leaves = head.key in _CTRL_C_KEYS or (
                head.key == Keys.Escape and opening.dialog.escapable
            )
            return not (leaves and opening.notice_shown)
        if opening.state is State.AVAILABLE:
            if (head.key == Keys.Escape and _SETTLE_SECONDS > 0
                    and time.monotonic() - opening.available_at < _DIALOG_TTIMEOUTLEN):
                # The terminal holds a lone Escape _DIALOG_TTIMEOUTLEN: one
                # read sooner than that after the dialog became available
                # (alone, or with the key read with it) was pressed while
                # it settled. It's dropped (with that key: G6), and the
                # dialog settles again; an open field edit stays open. This
                # comes before the edit's own keys.
                opening.settle_again()
                return True
            if opening.editing:
                # A field edit is on top: its keys are its own (Escape and
                # Ctrl+C end it). (An edit begins only at an available
                # dialog: one open while a notice stood in for it settles
                # again first, as the dialog.)
                return False
            # It takes every key, but soon after a field edit ended the
            # ones that would close the form the user is filling in: an
            # Escape or a Ctrl+C, and inline a digit that runs a numbered
            # action.
            if not opening.edit_just_ended():
                return False
            return (
                head.key == Keys.Escape
                or head.key in _CTRL_C_KEYS
                or self._runs_an_action(opening, head)
            )
        # G3: drawn and settling. Each key read restarts the quiet time;
        # the keys that move go through, but one that changes the focused
        # field's value (a checkbox's Left and Right: FieldControl.value_keys)
        # waits, as the keys that answer it do (Ctrl+C among them).
        opening.key_read()
        if head.key not in _MOVING_KEYS:
            return True
        focused = self._app.layout.current_control
        return head.key in getattr(focused, "value_keys", frozenset())

    def _runs_an_action(self, opening: Opening, head: KeyPress) -> bool:
        """Whether ``head`` is a digit that runs one of an inline dialog's
        numbered actions: RowNavigator's digits, bound while one of its rows
        has the cursor (not a widget in the body, nor a field's edit)."""
        return (
            head.key in _ACTION_KEYS
            and opening.dialog._placement == "inline"
            and isinstance(self._app.layout.current_control, RowControl)
        )

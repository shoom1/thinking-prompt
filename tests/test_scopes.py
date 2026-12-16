"""The scopes core: the quiet timer, scope states and the scope chain; a
dialog's opening."""
from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from types import SimpleNamespace

import pytest
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys

from thinking_prompt import ButtonConfig, Dialog, _scopes
from thinking_prompt._scopes import (
    KeyGate,
    Opening,
    PromptScope,
    QuietTimer,
    Scope,
    State,
    call_in,
    chain,
    innermost,
)


class Counter:
    def __init__(self) -> None:
        self.fired = 0

    def __call__(self) -> None:
        self.fired += 1


async def test_a_quiet_timer_fires_once_the_quiet_time_passes(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    counter = Counter()
    timer = QuietTimer(counter)
    timer.restart()
    assert timer.running
    await asyncio.sleep(0.1)
    assert counter.fired == 1
    assert not timer.running


async def test_a_restart_postpones_it(monkeypatch):
    """Each restart 0.1 s before the quiet time would end; checked 0.1 s
    before the last one's end, 0.2 s after the first one's would have."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.2)
    counter = Counter()
    timer = QuietTimer(counter)
    timer.restart()
    for _ in range(3):
        await asyncio.sleep(0.1)
        timer.restart()
    await asyncio.sleep(0.1)
    assert counter.fired == 0
    await asyncio.sleep(0.2)
    assert counter.fired == 1


async def test_a_zero_quiet_time_fires_inside_restart(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0)
    counter = Counter()
    timer = QuietTimer(counter)
    timer.restart()
    assert counter.fired == 1
    assert not timer.running


async def test_cancel_stops_it(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    counter = Counter()
    timer = QuietTimer(counter)
    timer.restart()
    timer.cancel()
    await asyncio.sleep(0.1)
    assert counter.fired == 0
    assert not timer.running


def test_a_scope_starts_entered_and_its_exit_is_final():
    scope = Scope()
    assert scope.state is State.ENTERED
    assert scope.is_open
    scope.exit()
    scope.exit()
    assert scope.state is State.EXITED
    assert not scope.is_open


async def test_call_in_pushes_the_scope_for_the_call_and_the_tasks_it_starts():
    scope = Scope()
    seen: list[tuple[Scope, ...]] = []

    def start() -> asyncio.Task[None]:
        assert chain()[-1] is scope

        async def child() -> None:
            seen.append(chain())

        return asyncio.ensure_future(child())

    task = call_in(scope, start)
    await task
    assert seen == [(scope,)]
    assert chain() == ()


def test_innermost_finds_the_nearest_of_a_kind():
    class A(Scope):
        pass

    class B(Scope):
        pass

    a1, a2, b = A(), A(), B()
    found: list[object] = []

    def f() -> None:
        found.extend([innermost(A), innermost(B)])

    call_in(a1, lambda: call_in(b, lambda: call_in(a2, f)))
    assert found[0] is a2
    assert found[1] is b
    assert innermost(A) is None


def _opening() -> Opening:
    """An opening of a dialog nobody shows, on the running loop."""
    dialog = Dialog("Q", "Sure?", [ButtonConfig("OK", result=True)])
    return Opening(dialog, None, asyncio.get_running_loop())


async def test_an_opening_is_available_a_quiet_time_after_its_first_draw(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    await asyncio.sleep(0.1)
    assert opening.state is State.ENTERED  # not drawn: the quiet time hasn't started
    assert not opening.shown
    opening.drawn(itself=True)
    assert opening.shown
    assert opening.state is State.ENTERED
    before = time.monotonic()
    await asyncio.sleep(0.15)
    assert opening.state is State.AVAILABLE
    assert opening.is_open
    assert opening.available_since is not None and opening.available_since >= before


async def test_a_key_read_while_it_settles_restarts_the_quiet_time(monkeypatch):
    """A key every 0.1 s, each 0.1 s before the quiet time would end: still
    settling two quiet times after the draw."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.2)
    opening = _opening()
    opening.drawn(itself=True)
    for _ in range(4):
        await asyncio.sleep(0.1)
        assert opening.state is State.ENTERED
        opening.key_read()
    await asyncio.sleep(0.3)
    assert opening.state is State.AVAILABLE


async def test_a_key_read_before_the_first_draw_starts_nothing(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    opening.key_read()
    await asyncio.sleep(0.15)
    assert opening.state is State.ENTERED


async def test_a_notice_drawn_in_its_place_starts_nothing(monkeypatch):
    """A render that drew a notice (or prompt_toolkit's "Window too small")
    in its place isn't its draw: the notice's time is kept, from the first
    such render on, and its first draw as itself clears it."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    before = time.monotonic()
    opening.drawn(itself=False)
    since = opening.notice_since
    assert since is not None and since >= before
    assert not opening.shown
    assert not opening._timer.running
    opening.drawn(itself=False)
    assert opening.notice_since == since  # still the first one's
    await asyncio.sleep(0.1)
    assert opening.state is State.ENTERED
    opening.drawn(itself=True)
    assert opening.notice_since is None
    assert opening.shown
    await asyncio.sleep(0.15)
    assert opening.state is State.AVAILABLE


async def test_a_notice_after_its_draw_drops_it_back(monkeypatch):
    """The terminal shrinks: settling or available, it isn't shown any more,
    and drawn again it settles anew."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    settling = _opening()
    settling.drawn(itself=True)
    settling.drawn(itself=False)
    assert not settling.shown and not settling._timer.running
    await asyncio.sleep(0.1)
    assert settling.state is State.ENTERED

    available = _opening()
    available.drawn(itself=True)
    await asyncio.sleep(0.1)
    assert available.state is State.AVAILABLE
    available.drawn(itself=False)
    assert available.state is State.ENTERED
    assert not available.shown
    assert available.available_since is None
    available.drawn(itself=True)
    assert available.shown and available._timer.running
    assert available.state is State.ENTERED
    await asyncio.sleep(0.1)
    assert available.state is State.AVAILABLE


async def test_a_draw_once_it_is_closed_changes_nothing():
    """Guard: the last render, after its result, is no notice."""
    opening = _opening()
    opening.drawn(itself=True)
    opening.answer("x")
    opening.drawn(itself=False)
    assert opening.state is State.UNAVAILABLE
    assert opening.notice_since is None
    assert opening.shown


def _drops(opening: Opening, key: Keys | str) -> bool:
    """Whether the key gate, a dialog's opening on top, drops ``key`` read alone."""
    processor = SimpleNamespace(key_buffer=[KeyPress(key)], input_queue=[])
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    return gate.drops()


async def test_under_a_notice_only_an_escape_pressed_since_gets_through():
    """The notice says Esc cancels: an Escape pressed since it was drawn
    reaches an escapable dialog. Any other key, an Escape pressed before it
    (typing going on), or one at a dialog that ignores Escape is dropped."""
    never_drawn = _opening()
    assert _drops(never_drawn, Keys.Escape)

    noticed = _opening()
    noticed.drawn(itself=False)
    assert not _drops(noticed, Keys.Escape)
    for key in (Keys.ControlM, Keys.Right, Keys.Tab, "y", " "):
        assert _drops(noticed, key), key
    noticed.notice_since = time.monotonic() + 60  # the Escape came before it
    assert _drops(noticed, Keys.Escape)

    dialog = Dialog("Q", "Sure?", [ButtonConfig("OK", result=True)], escapable=False)
    stuck = Opening(dialog, None, asyncio.get_running_loop())
    stuck.drawn(itself=False)
    assert _drops(stuck, Keys.Escape)


@pytest.mark.parametrize("end", [
    lambda opening: opening.answer("x"),
    lambda opening: opening.future.cancel(),
    lambda opening: opening.future.set_exception(EOFError()),
], ids=["answer", "cancel", "eof"])
async def test_setting_its_result_makes_it_unavailable(monkeypatch, end):
    """A result, a cancel or EOFError (the app exiting): whatever sets it."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    opening.drawn(itself=True)
    end(opening)
    await asyncio.sleep(0)  # the future's callbacks run
    assert opening.state is State.UNAVAILABLE
    assert not opening.is_open
    assert not opening._timer.running
    await asyncio.sleep(0.1)
    assert opening.state is State.UNAVAILABLE
    opening.exit()
    assert opening.state is State.EXITED
    if not opening.future.cancelled():
        opening.future.exception()  # retrieved: no "never retrieved" warning


async def test_an_answer_makes_it_unavailable_at_once():
    """A second key in the same read (two Enters) sees it: the future's
    callbacks wait for the next loop turn."""
    opening = _opening()
    opening.drawn(itself=True)
    assert opening.state is State.AVAILABLE  # the suite's quiet time is 0
    opening.answer("x")
    assert opening.state is State.UNAVAILABLE


async def test_an_answer_after_the_result_does_nothing():
    opening = _opening()
    opening.answer("first")
    opening.answer("second")
    assert opening.future.result() == "first"

    exited = _opening()
    exited.exit()
    exited.answer("late")
    assert not exited.future.done()


async def test_its_exit_is_final():
    """The future's callback, run after the manager's cleanup, leaves it exited."""
    opening = _opening()
    opening.answer("x")
    opening.exit()
    await asyncio.sleep(0)
    assert opening.state is State.EXITED


class _HoldingInput:
    """An input that held ``keys`` and releases them at its flush."""

    def __init__(self, *keys: KeyPress) -> None:
        self._keys = list(keys)

    def flush_keys(self) -> list[KeyPress]:
        return self._keys


async def test_an_escape_the_input_didnt_hold_is_judged_by_its_read_time():
    """Review Focus 1: a Windows console delivers Escape at once (no flush):
    it was pressed when it was read. One the input held (a lone Escape,
    released ttimeoutlen later through flush_keys()) was pressed that long
    before its read: before the dialog became available, it's dropped (G4)."""
    esc = KeyPress(Keys.Escape)
    processor = SimpleNamespace(key_buffer=[esc], input_queue=deque())
    app = SimpleNamespace(key_processor=processor, ttimeoutlen=0.5)
    opening = Opening(Dialog("T", "B", [ButtonConfig("OK")]), None, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.available_since = time.monotonic() - 0.1
    gate = KeyGate(app, lambda: opening)  # type: ignore[arg-type]
    assert gate.drops() is False

    esc2 = KeyPress(Keys.Escape)
    held = _HoldingInput(esc2)
    gate.watch(held)  # type: ignore[arg-type]
    assert held.flush_keys() == [esc2]
    processor.key_buffer = [esc2]
    assert gate.drops() is True  # held: pressed 0.5 s before its read

    gate.unwatch(held)  # type: ignore[arg-type]
    assert "flush_keys" not in vars(held)


def _available_opening(since: float) -> Opening:
    """An opening drawn and available since ``since``."""
    opening = Opening(Dialog("T", "B", [ButtonConfig("OK")]), None, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.available_since = since
    return opening


async def test_only_an_escape_the_input_held_is_judged_by_its_press_time():
    """The input holds only a lone Escape (it may start a sequence). A
    Windows pipe's flush_keys() also returns keys sent but not read yet: an
    Enter from it, judged pressed ttimeoutlen before its read, was dropped
    at a dialog available 0.1 s before."""
    enter = KeyPress(Keys.ControlM)
    processor = SimpleNamespace(key_buffer=[enter], input_queue=deque())
    app = SimpleNamespace(key_processor=processor, ttimeoutlen=0.5)
    gate = KeyGate(app, lambda: _available_opening(time.monotonic() - 0.1))  # type: ignore[arg-type]
    flushed = _HoldingInput(enter)
    gate.watch(flushed)  # type: ignore[arg-type]
    assert flushed.flush_keys() == [enter]
    assert gate.drops() is False


async def test_an_escape_read_with_a_cursor_reply_was_held():
    """vt100: a lone Escape the terminal held, then a cursor reply, are read
    together (Escape, CPRResponse), not from flush_keys(). The Escape was
    still pressed ttimeoutlen before its read: judged by its read time, a
    second Escape that answered what wasn't on screen closed the form."""
    esc = KeyPress(Keys.Escape)
    reply = KeyPress(Keys.CPRResponse, "\x1b[5;1R")
    processor = SimpleNamespace(key_buffer=[esc], input_queue=deque([reply]))
    app = SimpleNamespace(key_processor=processor, ttimeoutlen=0.5)
    opening = _available_opening(time.monotonic() - 0.1)
    assert KeyGate(app, lambda: opening).drops() is True  # type: ignore[arg-type]

    alone = SimpleNamespace(key_buffer=[esc], input_queue=deque())
    app_alone = SimpleNamespace(key_processor=alone, ttimeoutlen=0.5)
    assert KeyGate(app_alone, lambda: opening).drops() is False  # type: ignore[arg-type]


def test_unwatch_gives_the_input_back_its_own_flush_keys():
    """An input with a flush_keys of its own (wrapped by someone else)
    gets it back."""
    esc = KeyPress(Keys.Escape)
    inp = _HoldingInput()
    own = lambda: [esc]  # noqa: E731
    inp.flush_keys = own  # type: ignore[method-assign]
    gate = KeyGate(SimpleNamespace(), lambda: None)  # type: ignore[arg-type]
    gate.watch(inp)  # type: ignore[arg-type]
    assert inp.flush_keys() == [esc]
    nothing_queued = SimpleNamespace(input_queue=deque())
    assert gate._held(esc, nothing_queued)
    gate.unwatch(inp)  # type: ignore[arg-type]
    assert vars(inp)["flush_keys"] is own
    assert not gate._held(esc, nothing_queued)


def _clock(start: float = 1000.0) -> SimpleNamespace:
    """A stand-in for _scopes' time module: each read of the clock is 1 ms
    later than the one before."""
    ticks = itertools.count(start, 0.001)
    return SimpleNamespace(monotonic=lambda: next(ticks))


@pytest.mark.parametrize("quiet", [0.0, 0.3], ids=["the suite's quiet time", "a real one"])
async def test_the_key_that_finds_an_edit_ended_is_judged_after_that_end(monkeypatch, quiet):
    """An Escape ends an edit when prompt_toolkit's wait for an Alt key's
    rest is over; a key read before the draw that shows the edit gone finds
    it ended. Judged against the settling that end starts, a Down moves,
    whatever the quiet time: under the suite's 0, judged against an
    availability set during its own decision, it was dropped."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", quiet)
    monkeypatch.setattr(_scopes, "time", _clock())
    dialog = Dialog("T", "B", [ButtonConfig("OK")])
    opening = Opening(dialog, None, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.available_since = 999.0
    opening.editing = True  # an edit was on top...
    monkeypatch.setattr(dialog, "_is_editing", lambda: False)  # ...and has just ended
    processor = SimpleNamespace(key_buffer=[KeyPress(Keys.Down)], input_queue=deque())
    app = SimpleNamespace(key_processor=processor, ttimeoutlen=0.5)
    gate = KeyGate(app, lambda: opening)  # type: ignore[arg-type]
    try:
        assert gate.drops() is False
        assert not opening.editing
        assert opening.state is (State.AVAILABLE if quiet == 0 else State.ENTERED)
    finally:
        opening.exit()


async def test_a_held_keys_press_time_allows_for_the_clocks_tick(monkeypatch):
    """Windows, Python 3.10-3.12: the monotonic clock ticks every 15.625 ms,
    and asyncio runs a timer up to a tick early, so the input's ttimeoutlen
    wait can end a tick before ttimeoutlen has passed since the read. A
    lone Escape read as the dialog became available, released 10 ms early,
    was judged pressed before it."""
    monkeypatch.setattr(_scopes, "_CLOCK_TICK", 0.015625)
    monkeypatch.setattr(_scopes, "time", SimpleNamespace(monotonic=lambda: 1000.0 + 0.5 - 0.010))
    esc = KeyPress(Keys.Escape)
    processor = SimpleNamespace(key_buffer=[esc], input_queue=deque())
    app = SimpleNamespace(key_processor=processor, ttimeoutlen=0.5)
    opening = Opening(Dialog("T", "B", [ButtonConfig("OK")]), None, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.available_since = 1000.0
    gate = KeyGate(app, lambda: opening)  # type: ignore[arg-type]
    held = _HoldingInput(esc)
    gate.watch(held)  # type: ignore[arg-type]
    held.flush_keys()
    assert gate.drops() is False


async def test_a_dialog_whose_result_is_set_takes_no_keys():
    """G5: the result is set, the cleanup hasn't run: a moving key is dropped too."""
    opening = _opening()
    opening.drawn(itself=True)
    assert opening.state is State.AVAILABLE
    assert not _drops(opening, Keys.Tab)
    opening.answer("x")
    assert _drops(opening, Keys.Tab)


def test_a_prompt_starts_available():
    prompt = PromptScope()
    assert prompt.state is State.AVAILABLE
    assert prompt.is_available


async def test_a_reentered_prompt_holds_until_a_key_other_than_enter(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    prompt = PromptScope()
    prompt.reenter()
    assert prompt.state is State.ENTERED
    assert not prompt.is_available
    prompt.key_typed(submits=False)
    assert prompt.state is State.AVAILABLE
    await asyncio.sleep(0.2)
    assert prompt.state is State.AVAILABLE


async def test_a_reentered_prompt_is_available_after_the_quiet_time(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    prompt = PromptScope()
    prompt.reenter()
    assert prompt.state is State.ENTERED
    await asyncio.sleep(0.2)
    assert prompt.state is State.AVAILABLE


async def test_enter_at_a_reentered_prompt_restarts_its_quiet_time(monkeypatch):
    """An Enter every 0.1 s, each 0.1 s before the quiet time would end:
    still held 0.1 s after the re-entry's quiet time would have ended."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.2)
    prompt = PromptScope()
    prompt.reenter()
    for _ in range(2):
        await asyncio.sleep(0.1)
        prompt.key_typed(submits=True)
    await asyncio.sleep(0.1)  # 0.3 after the re-entry, 0.1 before the last Enter's quiet time ends
    assert prompt.state is State.ENTERED
    await asyncio.sleep(0.3)
    assert prompt.state is State.AVAILABLE


async def test_a_prompt_whose_exit_comes_stays_exited(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    prompt = PromptScope()
    prompt.reenter()
    prompt.exit()
    await asyncio.sleep(0.2)
    assert prompt.state is State.EXITED

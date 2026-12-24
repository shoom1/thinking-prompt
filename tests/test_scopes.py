"""The scopes core: the quiet timer, scope states and the scope chain; a
dialog's opening."""
from __future__ import annotations

import asyncio
from collections import deque
from types import SimpleNamespace

import pytest
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import UIContent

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
from thinking_prompt.rows import RowControl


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
    return Opening(dialog, asyncio.get_running_loop())


async def test_an_opening_is_available_a_quiet_time_after_its_first_draw(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    await asyncio.sleep(0.1)
    assert opening.state is State.ENTERED  # not drawn: the quiet time hasn't started
    assert not opening.shown
    opening.drawn(itself=True)
    assert opening.shown
    assert opening.state is State.ENTERED
    await asyncio.sleep(0.15)
    assert opening.state is State.AVAILABLE
    assert opening.is_open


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
    in its place isn't its draw: a notice is shown until its first draw as
    itself."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    opening.drawn(itself=False)
    assert opening.notice_shown
    assert not opening.shown
    assert not opening._timer.running
    opening.drawn(itself=False)
    assert opening.notice_shown
    await asyncio.sleep(0.1)
    assert opening.state is State.ENTERED
    opening.drawn(itself=True)
    assert not opening.notice_shown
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
    assert not opening.notice_shown
    assert opening.shown


def _drops(opening: Opening, key: Keys | str) -> bool:
    """Whether the key gate, a dialog's opening on top, drops ``key`` read alone."""
    processor = SimpleNamespace(key_buffer=[KeyPress(key)], input_queue=[])
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    return gate.drops()


async def test_under_a_notice_only_escape_and_ctrl_c_get_through():
    """The notice says Esc cancels: an Escape read under it reaches an
    escapable dialog, and Ctrl+C (SIGINT while the session prints) any
    dialog, one that ignores Escape too. Any other key, an Escape or a
    Ctrl+C at a dialog not drawn yet (typing going on), or an Escape at a
    dialog that ignores it is dropped."""
    never_drawn = _opening()
    for key in (Keys.Escape, Keys.ControlC, Keys.SIGINT):
        assert _drops(never_drawn, key), key

    noticed = _opening()
    noticed.drawn(itself=False)
    for key in (Keys.Escape, Keys.ControlC, Keys.SIGINT):
        assert not _drops(noticed, key), key
    for key in (Keys.ControlM, Keys.Right, Keys.Tab, "y", " "):
        assert _drops(noticed, key), key

    dialog = Dialog("Q", "Sure?", [ButtonConfig("OK", result=True)], escapable=False)
    stuck = Opening(dialog, asyncio.get_running_loop())
    stuck.drawn(itself=False)
    assert _drops(stuck, Keys.Escape)
    for key in (Keys.ControlC, Keys.SIGINT):
        assert not _drops(stuck, key), key


@pytest.mark.parametrize("key", [Keys.ControlC, Keys.SIGINT], ids=["ctrl-c", "sigint"])
async def test_ctrl_c_at_a_drawn_dialog_waits_until_it_is_available(monkeypatch, key):
    """Ctrl+C closes a dialog, so it waits as the keys that answer one do:
    dropped while it settles, the quiet time starting again; let through
    once it's available; dropped once its result is set (G5)."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.4)
    opening = _opening()
    try:
        opening.drawn(itself=True)
        await asyncio.sleep(0.2)
        assert _drops(opening, key)
        await asyncio.sleep(0.3)  # 0.5 s after the draw, 0.3 s after the key
        assert opening.state is State.ENTERED
        await asyncio.sleep(0.25)
        assert opening.state is State.AVAILABLE
        assert not _drops(opening, key)
        opening.answer("x")
        assert _drops(opening, key)
    finally:
        opening.exit()


async def test_a_cancel_from_code_closes_it_for_a_key_read_in_the_same_turn():
    """Guard (review 7 finding 2): a cancel of its awaiter (session.exit(),
    a task cancelled elsewhere) cancels its future at once, and the
    callback that marks it unavailable waits for the next loop turn: a key
    read in the same turn found it open (an Enter pressed its button). It's
    closed once its future is done: the key is dropped (G5). (Ctrl+C no
    longer cancels the awaiter: it answers the dialog in its own turn.)"""
    opening = _opening()
    try:
        opening.drawn(itself=True)
        assert opening.state is State.AVAILABLE  # the suite's quiet time is 0
        opening.future.cancel()
        assert opening.state is State.AVAILABLE  # its callbacks haven't run
        assert not opening.is_open
        assert _drops(opening, Keys.ControlM)
    finally:
        opening.exit()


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


@pytest.mark.parametrize("quiet", [0.0, 0.3], ids=["the suite's quiet time", "a real one"])
async def test_the_key_that_finds_an_edit_ended_is_judged_after_that_end(monkeypatch, quiet):
    """An Escape ends an edit when prompt_toolkit's wait for an Alt key's
    rest is over; a key read before the draw that shows the edit gone finds
    it ended. A Down moves, whatever the quiet time, and the dialog stays
    available: after an edit ends only the keys that close the dialog
    wait."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", quiet)
    dialog = Dialog("T", "B", [ButtonConfig("OK")])
    opening = Opening(dialog, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.editing = True  # an edit was on top...
    monkeypatch.setattr(dialog, "_is_editing", lambda: False)  # ...and has just ended
    processor = SimpleNamespace(key_buffer=[KeyPress(Keys.Down)], input_queue=deque())
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    try:
        assert gate.drops() is False
        assert not opening.editing
        assert opening.state is State.AVAILABLE
    finally:
        opening.exit()


class _Clock:
    """A stand-in for _scopes' time module, set by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _edit_just_ended(monkeypatch: pytest.MonkeyPatch, quiet: float) -> tuple[Opening, KeyGate, _Clock]:
    """An available opening whose field edit has just ended, the time
    standing still, and a key gate in front of it (``_read`` gives it
    keys)."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", quiet)
    clock = _Clock()
    monkeypatch.setattr(_scopes, "time", clock)
    dialog = Dialog("T", "B", [ButtonConfig("OK")])
    opening = Opening(dialog, asyncio.get_running_loop())
    opening.shown = True
    opening.state = State.AVAILABLE
    opening.editing = True
    monkeypatch.setattr(dialog, "_is_editing", lambda: False)
    processor = SimpleNamespace(key_buffer=[], input_queue=deque())
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    opening.follow_edit()
    return opening, gate, clock


def _read(gate: KeyGate, key: KeyPress | Keys | str, *rest: KeyPress) -> bool:
    """Whether ``gate`` drops ``key``, read with ``rest`` after it."""
    processor = gate._app.key_processor
    processor.key_buffer = [key if isinstance(key, KeyPress) else KeyPress(key)]
    processor.input_queue = deque(rest)
    return gate.drops()


async def test_soon_after_an_edit_ends_in_a_box_only_an_escape_waits(monkeypatch):
    """Review 6 finding 1: the dialog settled again once an edit ended, and
    every key restarted the wait: a form couldn't be filled at a normal
    pace. In a box only a second Escape waits (it would close the form,
    its edits with it), for the quiet time from the edit's end; the dialog
    stays available. (Inline, an action's digit waits too: below.)"""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    try:
        clock.now += 0.1
        assert _read(gate, Keys.Escape) is True
        for key in (Keys.Down, Keys.ControlM, "x", Keys.Tab):
            assert _read(gate, key) is False, key
        assert opening.state is State.AVAILABLE
        clock.now += 0.25  # 0.35 s after the edit's end
        assert _read(gate, Keys.Escape) is False
    finally:
        opening.exit()


async def test_an_escape_soon_after_an_edit_ends_is_dropped_whole(monkeypatch):
    """G6: an Alt key (Escape read with an arrow) soon after an edit ends
    is dropped with its arrow."""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    try:
        arrow = KeyPress(Keys.Down)
        assert _read(gate, Keys.Escape, arrow) is True
        assert _read(gate, arrow) is True  # the Escape's arrow
        assert _read(gate, Keys.Down) is False  # a Down of its own
    finally:
        opening.exit()


async def test_a_cursor_reply_read_after_an_escape_isnt_its_tail(monkeypatch):
    """Review 6 (mutant G08): G6 drops the key read with a dropped Escape
    (an Alt key's rest). A reply to the renderer's cursor request read
    after it isn't one: the Escape is judged alone, and the reply goes on
    to the renderer."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 5)
    opening = _opening()
    opening.drawn(itself=True)  # settling
    processor = SimpleNamespace(key_buffer=[], input_queue=deque())
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    try:
        reply = KeyPress(Keys.CPRResponse, "\x1b[5;1R")
        assert _read(gate, Keys.Escape, reply) is True  # an Escape at a settling dialog
        assert _read(gate, reply) is False
    finally:
        opening.exit()


async def test_the_wait_after_an_edit_is_fixed_from_its_end(monkeypatch):
    """A dropped Escape doesn't extend it: Escape pressed again and again
    still closes the form. Neither does another key."""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    try:
        for _ in range(5):
            clock.now += 0.05
            assert _read(gate, Keys.Escape) is True
            assert _read(gate, Keys.Down) is False
        clock.now += 0.06  # 0.31 s after the edit's end
        assert _read(gate, Keys.Escape) is False
    finally:
        opening.exit()


async def test_soon_after_an_edit_ends_a_ctrl_c_waits_as_an_escape_does(monkeypatch):
    """A second Ctrl+C pressed before the user saw the first one end the
    edit would close the form, its edits with it."""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    try:
        clock.now += 0.1
        assert _read(gate, Keys.ControlC) is True
        assert _read(gate, Keys.SIGINT) is True
        clock.now += 0.25  # 0.35 s after the edit's end
        assert _read(gate, Keys.ControlC) is False
        assert _read(gate, Keys.SIGINT) is False
    finally:
        opening.exit()


async def test_a_ctrl_c_read_just_after_it_became_available_is_taken(monkeypatch):
    """Guard: the rule for an Escape read sooner than _DIALOG_TTIMEOUTLEN
    after the dialog became available (pressed while it settled, held by
    the terminal) is Escape's alone: the terminal doesn't hold a Ctrl+C.
    One read 0.01 s after it became available gets through, and the
    dialog stays available."""
    opening, gate, clock = _just_available(monkeypatch)
    try:
        clock.now += 0.01
        assert _read(gate, Keys.ControlC) is False
        assert _read(gate, Keys.SIGINT) is False
        assert opening.state is State.AVAILABLE
    finally:
        opening.exit()


async def test_with_no_quiet_time_an_escape_after_an_edit_goes_through(monkeypatch):
    """The quiet time is read when the Escape is: the suite's 0 leaves no wait."""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.0)
    try:
        assert _read(gate, Keys.Escape) is False
    finally:
        opening.exit()


class _Row(RowControl):
    """One of a dialog's rows (RowNavigator's digits run actions there)."""

    def create_content(self, width: int, height: int) -> UIContent:
        return UIContent()


def _focused(gate: KeyGate, opening: Opening, placement: str, control: object) -> None:
    """``opening``'s dialog shown as ``placement``, ``control`` focused."""
    opening.dialog._placement = placement  # type: ignore[assignment]
    gate._app.layout = SimpleNamespace(current_control=control)  # type: ignore[attr-defined]


async def test_soon_after_an_edit_ends_an_inline_dialogs_digits_wait_too(monkeypatch):
    """The outside review's finding 7 (the user decided): a digit typed
    right after an edit's Enter, as if still typing, ran an inline
    dialog's numbered action (1. Save, the whole form). A digit that
    would run one waits as an Escape does, for the quiet time from the
    edit's end; other keys don't."""
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    _focused(gate, opening, "inline", _Row())
    try:
        clock.now += 0.1
        for key in "19":
            assert _read(gate, key) is True, key
        for key in ("0", "x", Keys.Down, Keys.ControlM):
            assert _read(gate, key) is False, key
        assert opening.state is State.AVAILABLE
        clock.now += 0.25  # 0.35 s after the edit's end
        assert _read(gate, "1") is False
    finally:
        opening.exit()


async def test_a_dropped_digit_doesnt_extend_the_wait(monkeypatch):
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    _focused(gate, opening, "inline", _Row())
    try:
        for _ in range(5):
            clock.now += 0.05
            assert _read(gate, "1") is True
        clock.now += 0.06  # 0.31 s after the edit's end
        assert _read(gate, "1") is False
    finally:
        opening.exit()


@pytest.mark.parametrize(("placement", "control"), [
    ("box", _Row()),  # a box has no numbered actions
    ("inline", object()),  # a widget in the body has the cursor (a TextArea)
], ids=["box", "not on a row"])
async def test_digits_that_run_no_action_go_through_after_an_edit(monkeypatch, placement, control):
    opening, gate, clock = _edit_just_ended(monkeypatch, 0.3)
    _focused(gate, opening, placement, control)
    try:
        clock.now += 0.1
        assert _read(gate, "1") is False
    finally:
        opening.exit()


def _just_available(monkeypatch: pytest.MonkeyPatch, quiet: float = 0.3) -> tuple[Opening, KeyGate, _Clock]:
    """An opening that has just become available (drawn, then the quiet
    time passed), the time standing still, and a key gate in front of it
    (``_read`` gives it keys)."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", quiet)
    clock = _Clock()
    monkeypatch.setattr(_scopes, "time", clock)
    opening = _opening()
    opening.drawn(itself=True)
    opening._timer.cancel()
    opening._quiet()  # the quiet time has passed
    assert opening.state is State.AVAILABLE
    processor = SimpleNamespace(key_buffer=[], input_queue=deque())
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: opening)  # type: ignore[arg-type]
    return opening, gate, clock


async def test_an_escape_read_just_after_it_became_available_settles_it_again(monkeypatch):
    """Review 7 finding 6: the terminal holds a lone Escape 0.05 s at a
    dialog (_DIALOG_TTIMEOUTLEN), so one read sooner than that after the
    dialog became available was pressed while it settled. It closed the
    dialog, or at one that ignores Escape let an Enter right after it
    press the focused button. It's dropped, and the dialog settles again."""
    opening, gate, clock = _just_available(monkeypatch)
    try:
        clock.now += 0.03
        assert _read(gate, Keys.Escape) is True
        assert opening.state is State.ENTERED
        assert opening._timer.running
    finally:
        opening.exit()


async def test_an_escape_read_later_or_another_key_read_as_soon_is_taken(monkeypatch):
    opening, gate, clock = _just_available(monkeypatch)
    try:
        clock.now += 0.03
        assert _read(gate, Keys.ControlM) is False
        clock.now += 0.03  # 0.06 s after it became available
        assert _read(gate, Keys.Escape) is False
        assert opening.state is State.AVAILABLE
    finally:
        opening.exit()


async def test_an_alt_key_read_just_after_it_became_available_is_dropped_whole(monkeypatch):
    """G6: an Escape read with an arrow (Alt+Up) is dropped with its arrow."""
    opening, gate, clock = _just_available(monkeypatch)
    try:
        clock.now += 0.03
        arrow = KeyPress(Keys.Up)
        assert _read(gate, Keys.Escape, arrow) is True
        assert opening.state is State.ENTERED
        assert _read(gate, arrow) is True  # the Escape's arrow
    finally:
        opening.exit()


async def test_an_escape_read_just_after_it_became_available_leaves_an_open_edit_open(monkeypatch):
    """Review 7 follow-up to finding 6: with an edit open (one open through
    a notice, the dialog drawn again and settling) the edit shortcut came
    first, and an Escape pressed in the last 0.05 s of the settle ended the
    edit, dropping its typing. The rule holds whether or not an edit is
    open: it's dropped, the dialog settles again, the edit stays open."""
    opening, gate, clock = _just_available(monkeypatch)
    try:
        monkeypatch.setattr(opening.dialog, "_is_editing", lambda: True)
        opening.editing = True
        clock.now += 0.03
        assert _read(gate, Keys.Escape) is True
        assert opening.state is State.ENTERED
        assert opening.editing
    finally:
        opening.exit()


async def test_with_no_quiet_time_an_escape_read_at_once_is_taken(monkeypatch):
    """The suite's 0: a dialog is available at its first draw, and an
    Escape read right after closes it."""
    opening, gate, clock = _just_available(monkeypatch, quiet=0.0)
    try:
        assert _read(gate, Keys.Escape) is False
        assert opening.state is State.AVAILABLE
    finally:
        opening.exit()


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


async def test_ctrl_c_at_a_reentered_prompt_is_let_through_and_keeps_the_hold(monkeypatch):
    """Guard: at the prompt Ctrl+C stops the query; it isn't typing, so an
    Enter after it still waits (G9). A key typed ends the hold."""
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 5)
    prompt = PromptScope()
    prompt.reenter()
    processor = SimpleNamespace(key_buffer=[], input_queue=deque())
    gate = KeyGate(SimpleNamespace(key_processor=processor), lambda: prompt)  # type: ignore[arg-type]
    try:
        assert _read(gate, Keys.ControlC) is False
        assert _read(gate, Keys.SIGINT) is False
        assert prompt.state is State.ENTERED
        assert _read(gate, "x") is False
        assert prompt.state is State.AVAILABLE
    finally:
        prompt.exit()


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

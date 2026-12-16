"""The scopes core: the quiet timer, scope states and the scope chain; a
dialog's opening."""
from __future__ import annotations

import asyncio
import time

import pytest

from thinking_prompt import ButtonConfig, Dialog, _scopes
from thinking_prompt._scopes import (
    Opening,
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
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    counter = Counter()
    timer = QuietTimer(counter)
    timer.restart()
    await asyncio.sleep(0.03)
    timer.restart()
    await asyncio.sleep(0.03)
    assert counter.fired == 0
    await asyncio.sleep(0.05)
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
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    opening.drawn(itself=True)
    started = time.monotonic()
    while time.monotonic() - started < 0.2:  # four quiet times, a key every 10 ms
        opening.key_read()
        await asyncio.sleep(0.01)
        assert opening.state is State.ENTERED
    await asyncio.sleep(0.15)
    assert opening.state is State.AVAILABLE


async def test_a_key_read_before_the_first_draw_starts_nothing(monkeypatch):
    monkeypatch.setattr(_scopes, "_SETTLE_SECONDS", 0.05)
    opening = _opening()
    opening.key_read()
    await asyncio.sleep(0.15)
    assert opening.state is State.ENTERED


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

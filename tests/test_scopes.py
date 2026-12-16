"""The scopes core: the quiet timer, scope states and the scope chain."""
from __future__ import annotations

import asyncio

from thinking_prompt import _scopes
from thinking_prompt._scopes import (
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


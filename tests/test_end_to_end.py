"""End-to-end tests: drive a running session with piped keystrokes.

Unit tests poke the key-binding handlers directly, which misses bugs that
only appear when the real key processor, input loop and Application run
together (e.g. several keys arriving in one read). These tests run
``session.run_async()`` against a pipe input and ``DummyOutput``.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import threading
import time
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager, suppress
from typing import Any, Callable
from unittest.mock import PropertyMock, patch

import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.application.current import set_app
from prompt_toolkit.data_structures import Size
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import BufferControl, HSplit
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.widgets import Button, Label, RadioList, TextArea

from tests.helpers import transcript_texts
from thinking_prompt import _scopes as scopes_module
from thinking_prompt import (
    ButtonConfig,
    CheckboxField,
    ChecklistField,
    ChoiceField,
    Dialog,
    DropdownField,
    Field,
    RadioField,
    SelectField,
    TextField,
    ThinkingPromptSession,
)

CTRL_A = "\x01"
CTRL_C = "\x03"
CTRL_D = "\x04"
CTRL_T = "\x14"
ENTER = "\r"
ESCAPE = "\x1b"
TAB = "\t"
SHIFT_TAB = "\x1b[Z"
DOWN = "\x1b[B"
PGUP = "\x1b[5~"
PGDN = "\x1b[6~"
UP = "\x1b[A"
RIGHT = "\x1b[C"
LEFT = "\x1b[D"


class _ShortOutput(DummyOutput):
    """A DummyOutput whose terminal is ``rows`` rows tall (DummyOutput: 40)
    and ``columns`` wide, with ``below_cursor`` rows free under the prompt
    if given."""

    def __init__(self, rows: int, below_cursor: int | None = None, columns: int = 80) -> None:
        super().__init__()
        self._rows = rows
        self._below_cursor = below_cursor
        self._columns = columns

    def resize(self, *, rows: int | None = None, columns: int | None = None) -> None:
        """Change the terminal's size; the next draw sees it."""
        self._rows = self._rows if rows is None else rows
        self._columns = self._columns if columns is None else columns

    def get_size(self) -> Size:
        return Size(rows=self._rows, columns=self._columns)

    def get_rows_below_cursor_position(self) -> int:
        if self._below_cursor is None:
            return super().get_rows_below_cursor_position()
        return self._below_cursor


class _RecordingOutput(_ShortOutput):
    """A _ShortOutput that keeps what's written to it, text and escapes."""

    def __init__(self, rows: int, columns: int = 80) -> None:
        super().__init__(rows, columns=columns)
        self.written: list[str] = []

    def write(self, data: str) -> None:
        self.written.append(data)

    def write_raw(self, data: str) -> None:
        self.written.append(data)

    def text(self) -> str:
        """Everything written, "\\r" dropped."""
        return "".join(self.written).replace("\r", "")


class _CprOutput(_RecordingOutput):
    """A _RecordingOutput that answers cursor-position requests the way a
    terminal does: a reply on ``inp`` 1 ms after the ask (row 5, column 1)."""

    responds_to_cpr = True

    def __init__(self, inp: PipeInput, rows: int = 12, columns: int = 80) -> None:
        _RecordingOutput.__init__(self, rows, columns=columns)
        self._inp = inp

    def get_rows_below_cursor_position(self) -> int:
        raise NotImplementedError  # as a vt100 output's does

    def ask_for_cpr(self) -> None:
        asyncio.get_running_loop().call_later(0.001, self._inp.send_text, "\x1b[5;1R")


def settings_form(fields: list[Any], *, title: str = "Settings", **kwargs: Any) -> Dialog:
    """A settings form as a client builds one: the fields, then Save (every
    value) and Cancel; 60 columns wide in a box unless ``width`` says."""
    kwargs.setdefault("width", 60)
    dialog = Dialog(title, fields=fields, **kwargs)
    dialog.buttons = [
        ButtonConfig("Save", handler=lambda: dialog.set_result(dialog.values)),
        ButtonConfig("Cancel"),
    ]
    return dialog


@contextmanager
def piped_session(
    *, rows: int | None = None, below_cursor: int | None = None, columns: int = 80, **kwargs: Any
) -> Iterator[tuple[ThinkingPromptSession, PipeInput]]:
    """A session whose Application reads from a pipe and renders nowhere
    (in a ``rows``-row, ``columns`` wide terminal if given, with ``below_cursor`` rows free
    under the prompt if given)."""
    output = DummyOutput() if rows is None else _ShortOutput(rows, below_cursor, columns)
    with create_pipe_input() as inp, create_app_session(input=inp, output=output):
        yield ThinkingPromptSession(**kwargs), inp


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll ``predicate`` on the event loop until it holds or time runs out."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.01)


def waiting_for_input(session: ThinkingPromptSession) -> bool:
    """True when the app is up and the input loop is awaiting a line."""
    pending = session._pending_input
    return session.app.is_running and pending is not None and not pending.done()


def echoed_inputs(session: ThinkingPromptSession) -> list[str]:
    """User inputs echoed into the transcript, in order."""
    return [
        entry.fragments[1][1].rstrip("\n")
        for entry in session._display.transcript.iter_entries()
        if entry.kind == "formatted"
    ]


def dialog_open(session: ThinkingPromptSession) -> bool:
    dm = session._dialog_manager
    return dm is not None and dm._opening is not None


def dialog_rendered(session: ThinkingPromptSession) -> bool:
    """The open dialog has been drawn at least once. prompt_toolkit's Tab
    navigation only considers windows visible in the last render, so send
    navigation keys (Tab/Shift-Tab) only after this holds."""
    layout = session.app.layout
    return dialog_open(session) and layout.current_window in layout.visible_windows


def _subclasses(cls: type) -> set[type]:
    """Every subclass of ``cls``, its subclasses' too."""
    found = set(cls.__subclasses__())
    for sub in list(found):
        found |= _subclasses(sub)
    return found


class KeyCounter:
    """Counts the keys the session's key processor has handled, a key a
    dialog drops included, a cursor-position reply not."""

    def __init__(self, session: ThinkingPromptSession) -> None:
        self.count = 0
        session.app.key_processor.after_key_press += self._pressed

    def _pressed(self, _: Any) -> None:
        self.count += 1

    async def reaches(self, n: int, timeout: float = 2.0) -> None:
        """Wait until ``n`` keys have been handled."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self.count < n:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"{self.count} keys handled, not {n}")
            await asyncio.sleep(0.01)


def at_own_draw(
    session: ThinkingPromptSession, inp: PipeInput, keys: str, *, hold: float = 0.0
) -> None:
    """Once: in the loop turn after the first render that shows the open
    dialog, send ``keys`` (if any), then block the loop for ``hold`` seconds."""
    app = session.app
    scheduled = False

    def act() -> None:
        # Removed here, not in after_render: a handler removed during the
        # event's own iteration makes it skip the next one.
        app.after_render.remove_handler(after_render)
        if keys:
            inp.send_text(keys)
        if hold > 0:
            time.sleep(hold)

    def after_render(_: Any) -> None:
        nonlocal scheduled
        if scheduled or not dialog_rendered(session):
            return
        scheduled = True
        asyncio.get_running_loop().call_soon(act)

    app.after_render += after_render


def keys_after_own_draw(
    session: ThinkingPromptSession, inp: PipeInput, steps: list[tuple[float, str]]
) -> None:
    """Once: send each step's keys its seconds after the loop turn that
    follows the first render showing the open dialog."""
    app = session.app
    scheduled = False

    def start() -> None:
        app.after_render.remove_handler(after_render)  # (see at_own_draw)
        loop = asyncio.get_running_loop()
        for at, keys in steps:
            loop.call_later(at, inp.send_text, keys)

    def after_render(_: Any) -> None:
        nonlocal scheduled
        if scheduled or not dialog_rendered(session):
            return
        scheduled = True
        asyncio.get_running_loop().call_soon(start)

    app.after_render += after_render


def press_ctrl_c(session: ThinkingPromptSession, inp: PipeInput, how: str) -> None:
    """Ctrl+C as the terminal sends it ("ctrl-c"), or as SIGINT ("sigint"),
    as it comes while the session prints (the terminal in cooked mode)."""
    if how == "sigint":
        session.app.key_processor.send_sigint()
    else:
        inp.send_text(CTRL_C)


def inline_open(session: ThinkingPromptSession) -> bool:
    dm = session._dialog_manager
    return dm is not None and dm.inline_view is not None


def screen_rows(session: ThinkingPromptSession) -> list[str]:
    """The last rendered frame as text, one string per row, its indent kept."""
    screen = session.app.renderer.last_rendered_screen
    if screen is None:
        return []
    # screen.width only counts columns some windows widened it to (it can
    # stay 0): read the terminal's full width.
    width = max(screen.width, session.app.output.get_size().columns)
    return [
        "".join(screen.data_buffer[y][x].char for x in range(width)).rstrip()
        for y in range(screen.height)
    ]


def screen_lines(session: ThinkingPromptSession) -> list[str]:
    """The last rendered frame as text, one stripped string per row."""
    return [row.strip() for row in screen_rows(session)]


def record_dialog_frames(session: ThinkingPromptSession) -> list[list[str]]:
    """Every frame rendered while a dialog is open, from now on, as screen_lines()."""
    frames: list[list[str]] = []
    render = session.app.renderer.render

    def recording(app: Any, layout: Any, is_done: bool = False) -> None:
        render(app, layout, is_done)
        if dialog_open(session):
            frames.append(screen_lines(session))

    session.app.renderer.render = recording  # type: ignore[method-assign]
    return frames


async def first_dialog_frame(
    open_dialog: Callable[[ThinkingPromptSession], Any], **session_kwargs: Any
) -> list[str]:
    """The first frame drawn with the dialog that ``open_dialog`` opens; the
    dialog is closed with Escape afterwards."""
    closed: list[bool] = []

    async def handler(text: str) -> None:
        await open_dialog(session)
        closed.append(True)

    with piped_session(**session_kwargs) as (session, inp):
        frames = record_dialog_frames(session)

        async def script(run: asyncio.Task[None]) -> None:
            inp.send_text("go" + ENTER)
            await wait_until(lambda: len(frames) > 0)
            inp.send_text(ESCAPE)
            await wait_until(lambda: closed == [True])

        await run_with(session, handler, script)
    return frames[0]


def prompt_and_status_rows(session: ThinkingPromptSession) -> tuple[int, int]:
    """The prompt's row and the status bar's row in the last rendered frame."""
    where = session.app.renderer.last_rendered_screen.visible_windows_to_write_positions
    prompt = next(
        w for w in where
        if isinstance(w.content, BufferControl) and w.content.buffer is session._default_buffer
    )
    status = next(w for w in where if w.style == "class:status")
    return where[prompt].ypos, where[status].ypos


def inline_height(session: ThinkingPromptSession) -> int:
    """The inline dialog's rows in the last frame: between the separator
    under the prompt and the status bar."""
    prompt, status = prompt_and_status_rows(session)
    return status - prompt - 2


def cursor_row(session: ThinkingPromptSession) -> str | None:
    """The rendered row under the ❯ cursor, e.g. "❯ 1. Yes" (None if none is drawn)."""
    return next((line for line in screen_lines(session) if line.startswith("❯")), None)


async def run_with(
    session: ThinkingPromptSession,
    handler: Callable[[str], Any],
    script: Callable[[asyncio.Task[None]], Awaitable[None]],
    *,
    before_run: Callable[[], Any] | None = None,
) -> None:
    """Run the session while ``script`` drives it; always tear down.
    ``before_run`` runs in the app's task just before ``run_async()``, as
    an app's own setup does (e.g. opening a startup status box)."""

    async def app() -> None:
        if before_run is not None:
            before_run()
        await session.run_async(handler)

    run = asyncio.create_task(app())
    try:
        await wait_until(lambda: waiting_for_input(session))
        await script(run)
    finally:
        if not run.done():
            session.exit()
        await asyncio.wait_for(run, timeout=2)


class TestTimingHelpers:
    async def test_a_key_counter_counts_a_key_a_dialog_drops(self, quiet_time):
        """A key a dialog drops (sent at its first draw: it settles) is still
        a handled key. (Not one sent before the draw: on Windows a pipe
        parses keys as they're sent, and the dialog's open discards them
        unhandled.)"""
        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def handler(text: str) -> None:
                at_own_draw(session, inp, "x")  # dropped: the dialog settles
                await session.yes_no_dialog("Q", "Sure?")

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(4)  # g, o, Enter, x
                assert dialog_open(session)

            await run_with(session, handler, script)

    async def test_at_own_draw_sends_in_the_turn_after_the_first_draw(self):
        seen: list[bool] = []
        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def handler(text: str) -> None:
                at_own_draw(session, inp, RIGHT, hold=0.1)
                await session.yes_no_dialog("Q", "Sure?")

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(4)  # g, o, Enter, Right
                seen.append(dialog_rendered(session))
                inp.send_text(ENTER)  # Right moved the focus to No
                await wait_until(lambda: not dialog_open(session))

            await run_with(session, handler, script)
        assert seen == [True]


class TestCtrlCWithIdleBox:
    async def test_ctrl_c_clears_orphan_box_and_keeps_accepting_input(self):
        """A box the app's own task opened while idle (e.g. a startup status
        box): Ctrl+C clears it, and the session keeps delivering input
        afterwards."""
        delivered: list[str] = []

        async def handler(text: str) -> None:
            delivered.append(text)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text(CTRL_C)
                await wait_until(lambda: not session.is_thinking)
                assert not run.done(), "Ctrl+C with an open box must not exit"
                inp.send_text("hello" + ENTER)
                await wait_until(lambda: delivered == ["hello"])

            await run_with(
                session, handler, script,
                before_run=lambda: session.start_thinking(title="startup status"),
            )


LONG = "\n".join(f"line {i}" for i in range(40))


class TestBoxLifecycle:
    async def test_ctrl_t_edits_the_prompt_once_the_boxes_are_gone(self):
        """Expanding a box doesn't outlive it: with no box left, Ctrl+T is
        the editor's transpose-chars again."""
        release = asyncio.Event()

        async def handler(text: str) -> None:
            async with session.thinking() as ctx:
                ctx.append(LONG)
                await release.wait()

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: session.is_thinking)
                inp.send_text(CTRL_T)
                await wait_until(lambda: session._manager.is_expanded)

                release.set()
                await wait_until(lambda: waiting_for_input(session) and not session.is_thinking)
                inp.send_text("ab")
                await wait_until(lambda: session._default_buffer.text == "ab")
                inp.send_text(CTRL_T)
                await wait_until(lambda: session._default_buffer.text == "ba")

            await run_with(session, handler, script)

    async def test_a_background_box_survives_an_unrelated_handler(self):
        """A box opened by a background task stays open when a handler
        that didn't open it ends, and finishes into the transcript normally."""
        delivered: list[str] = []
        opened, gate = asyncio.Event(), asyncio.Event()

        def handler(text: str) -> None:
            delivered.append(text)

        async def background() -> None:
            async with session.thinking(title="Indexing") as ctx:
                ctx.append("indexed 1\n")
                opened.set()
                await gate.wait()

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(background())
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text("hi" + ENTER)
                await wait_until(lambda: delivered == ["hi"] and waiting_for_input(session))
                assert session.is_thinking

                gate.set()
                await asyncio.wait_for(task, 2)
                assert not session.is_thinking
                assert any("indexed 1" in text for text in transcript_texts(session._display))

            await run_with(session, handler, script)

    async def test_a_box_a_background_task_leaves_open_ends_with_the_task(self):
        """start_thinking() in a task that returns: its box ends then, echoed
        once, not at the next handler's end, Ctrl+C or exit."""
        boxes: list[Any] = []

        async def background() -> None:
            box = session.start_thinking(title="Indexing")
            box.append("indexed 1\n")
            boxes.append(box)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                await asyncio.create_task(background())
                await wait_until(lambda: not session.is_thinking)
                assert boxes[0].is_finished
                transcript = transcript_texts(session._display)
                assert sum("indexed 1" in text for text in transcript) == 1
                assert "Operation cancelled...\n" not in transcript

            await run_with(session, lambda text: None, script)

    async def test_a_cancelled_background_tasks_box_ends_and_says_so(self):
        """As a cancelled thinking() block does: the box's content, then
        one "Operation cancelled..." line."""
        opened = asyncio.Event()

        async def background() -> None:
            session.start_thinking(title="Watching").append("watched 1\n")
            opened.set()
            await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(background())
                await asyncio.wait_for(opened.wait(), 2)
                task.cancel()
                await wait_until(lambda: not session.is_thinking)
                transcript = transcript_texts(session._display)
                assert transcript[-2:] == ["watched 1\n", "Operation cancelled...\n"]

            await run_with(session, lambda text: None, script)

    async def test_a_cancelled_task_says_so_once_for_all_its_boxes(self):
        """A thinking() block and a start_thinking() box, one cancel: one
        "Operation cancelled..." after both."""
        opened = asyncio.Event()

        async def background() -> None:
            session.start_thinking(title="Other").append("other box\n")
            async with session.thinking(title="Block") as box:
                box.append("block box\n")
                opened.set()
                await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(background())
                await asyncio.wait_for(opened.wait(), 2)
                task.cancel()
                await wait_until(lambda: not session.is_thinking)
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1, transcript
                assert transcript[-1] == "Operation cancelled...\n"

            await run_with(session, lambda text: None, script)

    @staticmethod
    async def _nested_blocks(session: ThinkingPromptSession, opened: asyncio.Event) -> None:
        async with session.thinking(title="Agent") as outer:
            outer.append("planning\n")
            async with session.thinking(title="Tool") as inner:
                inner.append("tool running\n")
                opened.set()
                await asyncio.sleep(3600)

    async def test_a_cancelled_task_says_so_once_after_nested_blocks(self):
        """The cancel ends the inner block, then the outer one: one line,
        after both."""
        opened = asyncio.Event()
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(self._nested_blocks(session, opened))
                await asyncio.wait_for(opened.wait(), 2)
                task.cancel()
                await wait_until(lambda: not session.is_thinking)
                await asyncio.sleep(0.05)  # the task's done callbacks
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1, transcript
                assert transcript[-1] == "Operation cancelled...\n"

            await run_with(session, lambda text: None, script)

    async def test_a_query_the_app_stopping_cancels_says_so_once_after_nested_blocks(self):
        opened = asyncio.Event()

        async def handler(text: str) -> None:
            await self._nested_blocks(session, opened)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await asyncio.wait_for(opened.wait(), 2)
                session.exit()
                await asyncio.wait_for(run, 2)
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1, transcript
                assert transcript[-1] == "Operation cancelled...\n"

            await run_with(session, handler, script)

    async def test_nested_blocks_under_a_caught_time_limit_say_nothing(self):
        """Two nested thinking() blocks under one time limit the query
        catches both end cancelled; the query answers. The query didn't end
        cancelled, so no "Operation cancelled..." line."""

        async def tool() -> None:
            async with session.thinking(title="Outer"):
                async with session.thinking(title="Inner") as box:
                    box.append("working\n")
                    await asyncio.sleep(3600)

        async def handler(text: str) -> None:
            try:
                await asyncio.wait_for(tool(), 0.05)
            except asyncio.TimeoutError:
                pass
            session.add_response("final answer")

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(
                    lambda: "final answer\n" in transcript_texts(session._display) and waiting_for_input(session)
                )
                await asyncio.sleep(0.05)
                assert "Operation cancelled...\n" not in transcript_texts(session._display)

            await run_with(session, handler, script)

    async def test_a_task_the_query_left_running_says_its_line_when_cancelled_later(self):
        """A task the query started inherits its context, and outlives it:
        cancelled after the query ended, its box ends with the line."""
        left: list[asyncio.Task[None]] = []

        async def worker() -> None:
            async with session.thinking(title="Background") as box:
                box.append("still going\n")
                await asyncio.sleep(3600)

        async def handler(text: str) -> None:
            left.append(asyncio.ensure_future(worker()))
            await asyncio.sleep(0.05)
            session.add_response("query done")

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(
                    lambda: "query done\n" in transcript_texts(session._display) and waiting_for_input(session)
                )
                left[0].cancel()
                await wait_until(lambda: left[0].done())
                await asyncio.sleep(0.05)
                assert transcript_texts(session._display).count("Operation cancelled...\n") == 1

            await run_with(session, handler, script)

    @staticmethod
    async def _agent(session: ThinkingPromptSession) -> None:
        """An outer box, and under it a tool box whose time limit runs out:
        the task cancels itself and catches the cancel (as asyncio.timeout()
        does), then goes on to its answer."""
        async with session.thinking(title="Agent") as outer:
            outer.append("planning\n")
            me = asyncio.current_task()
            assert me is not None
            try:
                async with session.thinking(title="Tool") as tool:
                    tool.append("tool running\n")
                    asyncio.get_running_loop().call_soon(me.cancel)
                    await asyncio.sleep(3600)
            except asyncio.CancelledError:
                if hasattr(me, "uncancel"):  # 3.11+
                    me.uncancel()
            outer.append("tool timed out; going on\n")
        session.add_response("final answer")

    async def test_a_cancel_a_task_catches_under_an_outer_box_says_nothing(self):
        """The task went on and succeeded: nothing was cancelled."""
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                await asyncio.create_task(self._agent(session))
                await asyncio.sleep(0.05)  # the task's done callbacks
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript
                assert "final answer" in transcript[-1]

            await run_with(session, lambda text: None, script)

    @staticmethod
    async def _agent_with_a_started_box(session: ThinkingPromptSession) -> None:
        """As _agent, with the outer box a start_thinking() box it leaves for
        its task's end: no thinking() block of its ends after the cancel."""
        outer = session.start_thinking(title="Agent")
        outer.append("planning\n")
        me = asyncio.current_task()
        assert me is not None
        try:
            async with session.thinking(title="Tool") as tool:
                tool.append("tool running\n")
                asyncio.get_running_loop().call_soon(me.cancel)
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            if hasattr(me, "uncancel"):  # 3.11+
                me.uncancel()
        outer.append("tool timed out; going on\n")
        session.add_response("final answer")

    @pytest.mark.parametrize("where", ["task", "query"])
    async def test_a_caught_cancel_under_a_started_box_says_nothing(self, where):
        """The box ends with its task, which wasn't cancelled: no line."""
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                if where == "task":
                    await asyncio.create_task(self._agent_with_a_started_box(session))
                else:
                    await session.query(self._agent_with_a_started_box(session))
                await asyncio.sleep(0.05)  # the task's done callbacks
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript
                assert not session.is_thinking

            await run_with(session, lambda text: None, script)

    async def test_a_caught_cancel_owes_no_line_to_a_later_cancel(self):
        """The task caught the inner block's cancel and its outer block
        ended: cancelled later with no box open, it ends nothing, so
        nothing is said."""
        done_agent = asyncio.Event()

        async def agent_then_wait() -> None:
            await self._agent(session)
            done_agent.set()
            await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(agent_then_wait())
                await asyncio.wait_for(done_agent.wait(), 2)
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await asyncio.sleep(0.05)  # the task's done callbacks
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript

            await run_with(session, lambda text: None, script)

    async def test_a_cancel_a_query_catches_under_an_outer_box_says_nothing(self):
        async def handler(text: str) -> None:
            await self._agent(session)

        with piped_session() as (session, inp):

            def answered() -> bool:
                return any("final answer" in text for text in transcript_texts(session._display))

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: answered() and waiting_for_input(session))
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript
                assert "final answer" in transcript[-1]

            await run_with(session, handler, script)

    @staticmethod
    async def _agent_with_tool_timeout(session: ThinkingPromptSession, how: str) -> None:
        """An outer box, and a tool box under a time limit that runs out in a
        task of its own (wait_for() runs it in one before 3.12; gather() and
        a task always do). The query catches the timeout and answers."""

        async def tool() -> None:
            async with session.thinking(title="Tool") as box:
                box.append("tool running\n")
                await asyncio.sleep(3600)

        async def started_tool() -> None:
            session.start_thinking(title="Tool").append("tool running\n")
            await asyncio.sleep(3600)

        async with session.thinking(title="Agent") as outer:
            outer.append("planning\n")
            try:
                if how == "wait_for":
                    await asyncio.wait_for(tool(), 0.05)
                elif how == "gather":
                    await asyncio.gather(asyncio.wait_for(tool(), 0.05))
                elif how == "task":
                    await asyncio.wait_for(asyncio.ensure_future(tool()), 0.05)
                else:  # a start_thinking() box, ended with its task
                    await asyncio.wait_for(asyncio.ensure_future(started_tool()), 0.05)
            except asyncio.TimeoutError:
                outer.append("tool timed out; going on\n")
        session.add_response("final answer")

    @pytest.mark.parametrize("how", ["wait_for", "gather", "task", "start_thinking"])
    async def test_a_tool_timeout_a_query_catches_says_nothing(self, how):
        """The time limit cancelled the tool's own task, whose box said
        "Operation cancelled...", though the query caught the timeout and
        answered."""

        async def handler(text: str) -> None:
            await self._agent_with_tool_timeout(session, how)

        with piped_session() as (session, inp):

            def answered() -> bool:
                return any("final answer" in text for text in transcript_texts(session._display))

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: answered() and waiting_for_input(session))
                await asyncio.sleep(0.05)  # the tool task's done callbacks
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript
                # A start_thinking() box ends with its task: on 3.12+ that
                # can be after the answer.
                assert "final answer\n" in transcript

            await run_with(session, handler, script)

    @staticmethod
    async def _lone_block_timeout(session: ThinkingPromptSession, how: str) -> None:
        """A query's only box, under a time limit it catches: in its own task
        ("self": it cancels itself, as asyncio.timeout() does, or wait_for()
        on 3.12+), or wait_for()'s, whose task is the query's before 3.12."""

        async def tool() -> None:
            async with session.thinking(title="Tool") as box:
                box.append("tool running\n")
                if how == "self":
                    me = asyncio.current_task()
                    assert me is not None
                    asyncio.get_running_loop().call_soon(me.cancel)
                await asyncio.sleep(3600)

        if how == "self":
            try:
                await tool()
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if me is not None and hasattr(me, "uncancel"):  # 3.11+
                    me.uncancel()
        else:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(tool(), 0.05)
        session.add_response("final answer")

    @pytest.mark.parametrize("how", ["self", "wait_for"])
    async def test_a_time_limit_a_query_catches_on_its_only_box_says_nothing(self, how):
        """Said at once for the query's own task (wait_for() on 3.12+), and
        not for wait_for()'s task before 3.12: one rule for both now."""

        async def handler(text: str) -> None:
            await self._lone_block_timeout(session, how)

        with piped_session() as (session, inp):

            def answered() -> bool:
                return any("final answer" in text for text in transcript_texts(session._display))

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: answered() and waiting_for_input(session))
                transcript = transcript_texts(session._display)
                assert "Operation cancelled...\n" not in transcript, transcript

            await run_with(session, handler, script)

    async def test_the_app_stopping_ends_a_query_and_its_awaited_task_under_one_line(self):
        """The query's own box said its line, then the task's box, ending
        after it, owed another."""
        opened = asyncio.Event()

        async def tool() -> None:
            session.start_thinking(title="Tool").append("tool running\n")
            opened.set()
            await asyncio.sleep(3600)

        async def handler(text: str) -> None:
            async with session.thinking(title="Agent") as outer:
                outer.append("planning\n")
                await asyncio.create_task(tool())

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await asyncio.wait_for(opened.wait(), 2)
                session.exit()
                await asyncio.wait_for(run, 2)
                await asyncio.sleep(0.05)  # the task's done callbacks
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1, transcript
                assert transcript[-1] == "Operation cancelled...\n"

            await run_with(session, handler, script)

    async def test_the_app_stopping_ends_a_querys_sub_task_boxes_under_one_line(self):
        """Each sub-task box the stop ended said a line of its own."""
        opened = asyncio.Event()

        async def tool(name: str) -> None:
            async with session.thinking(title=name) as box:
                box.append(f"{name} running\n")
                opened.set()
                await asyncio.sleep(3600)

        async def handler(text: str) -> None:
            async with session.thinking(title="Agent") as outer:
                outer.append("planning\n")
                await asyncio.gather(tool("one"), tool("two"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await asyncio.wait_for(opened.wait(), 2)
                await asyncio.sleep(0.05)  # both tools running
                session.exit()
                await asyncio.wait_for(run, 2)
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1, transcript
                assert transcript[-1] == "Operation cancelled...\n"

            await run_with(session, handler, script)

    async def test_ctrl_c_ends_a_querys_sub_task_boxes_under_one_line(self):
        """The query cancels its sub-task as it unwinds: the sub-task's box
        ends with it, and one "Operation cancelled..." follows all the boxes
        the Ctrl+C ended."""

        async def child() -> None:
            session.start_thinking(title="Child").append("child working\n")
            await asyncio.sleep(3600)

        async def handler(text: str) -> None:
            sub = asyncio.create_task(child())
            try:
                async with session.thinking(title="Parent") as box:
                    box.append("parent working\n")
                    await asyncio.sleep(3600)
            finally:
                sub.cancel()
                with suppress(asyncio.CancelledError):
                    await sub

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: session._manager.active_count == 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: waiting_for_input(session) and not session.is_thinking)
                transcript = transcript_texts(session._display)
                assert transcript.count("Operation cancelled...\n") == 1
                assert transcript[-1] == "Operation cancelled...\n"
                assert "child working\n" in transcript and "parent working\n" in transcript

            await run_with(session, handler, script)

    async def test_ctrl_c_during_a_handler_echoes_its_box_then_says_so(self):
        async def handler(text: str) -> None:
            async with session.thinking() as ctx:
                ctx.append("working\n")
                await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: session.is_thinking)
                inp.send_text(CTRL_C)
                await wait_until(lambda: waiting_for_input(session) and not session.is_thinking)

                transcript = transcript_texts(session._display)
                assert sum("working" in text for text in transcript) == 1
                assert transcript[-1] == "Operation cancelled...\n"
                assert not run.done()

            await run_with(session, handler, script)

    async def test_ctrl_c_sent_as_a_signal_stops_the_handler_too(self):
        """While the session prints (run_in_terminal), the terminal is in
        cooked mode: Ctrl+C arrives as SIGINT, which prompt_toolkit turns
        into the <sigint> key."""

        async def handler(text: str) -> None:
            async with session.thinking() as ctx:
                ctx.append("working\n")
                await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: session.is_thinking)
                session.app.key_processor.send_sigint()
                await wait_until(lambda: waiting_for_input(session) and not session.is_thinking)
                assert transcript_texts(session._display)[-1] == "Operation cancelled...\n"

            await run_with(session, handler, script)


async def settled_renders(session: ThinkingPromptSession, quiet: float = 0.15) -> int:
    """The app's render count once it hasn't redrawn for ``quiet`` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    count, still_since = session.app.render_counter, loop.time()
    while loop.time() - still_since < quiet:
        if loop.time() > deadline:
            raise AssertionError("the app kept redrawing")
        await asyncio.sleep(0.01)
        if session.app.render_counter != count:
            count, still_since = session.app.render_counter, loop.time()
    return count


def on_screen(session: ThinkingPromptSession, text: str) -> bool:
    return any(text in line for line in screen_lines(session))


def on_frame(frame: list[str], text: str) -> bool:
    return any(text in line for line in frame)


def box_height(lines: list[str]) -> int:
    """The box dialog's rows in ``lines`` (screen_lines()): its top border to its bottom border."""
    top = next(i for i, line in enumerate(lines) if "┌" in line)
    bottom = max(i for i, line in enumerate(lines) if "┘" in line)
    return bottom - top + 1


def first_line_shown(session: ThinkingPromptSession) -> int | None:
    """The first of "line 00", "line 01", ... on screen, or None."""
    shown = [i for i in range(100) if on_screen(session, f"line {i:02}")]
    return shown[0] if shown else None


class TestABoxsTextIsReadOncePerFrame:
    """A frame reads each box's text once: its height, its rows and its
    lines all come from that one read. Read at every step, a box a thread
    wrote to faster than an "ansi" box parses found more text each time,
    so the frame didn't end until the writer stopped (3.7 s for 10 MB of
    colored output, Ctrl+C unanswered); a content callback ran seven times
    a frame."""

    async def test_a_content_callback_runs_once_a_frame(self):
        calls: dict[int, int] = {}

        def lines() -> str:
            frame = session.app.render_counter
            calls[frame] = calls.get(frame, 0) + 1
            return "\n".join(f"line {i}" for i in range(frame % 7 + 3))

        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                session.start_thinking(lines, title="Polled")
                await wait_until(lambda: len(calls) >= 4)
                assert max(calls.values()) == 1, calls

            await run_with(session, lambda text: None, script)

    async def test_text_written_during_a_frame_shows_in_the_next(self):
        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                box = session.start_thinking(title="Streaming")
                box.append("first\n")
                await wait_until(lambda: on_screen(session, "first"))
                box.append("second\n")
                await wait_until(lambda: on_screen(session, "second"))

            await run_with(session, lambda text: None, script)


class TestRedraws:
    """The screen is redrawn when something changes or animates, never on
    a fixed timer."""

    async def test_an_idle_prompt_is_not_redrawn(self):
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                before = await settled_renders(session)
                await asyncio.sleep(0.3)
                assert session.app.render_counter == before

            await run_with(session, lambda text: None, script)

    async def test_a_spinner_turns_while_its_box_is_open_then_redraws_stop(self):
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                ctx = session.start_thinking(title="Working")
                headers: set[str] = set()

                def spinner_turned() -> bool:
                    headers.update(line for line in screen_lines(session) if "Working" in line)
                    return len(headers) >= 2  # the spinner frame changed

                await wait_until(spinner_turned)

                ctx.finish()
                before = await settled_renders(session)
                await asyncio.sleep(0.3)
                assert session.app.render_counter == before

            await run_with(session, lambda text: None, script)

    async def test_a_box_without_a_spinner_is_redrawn_only_when_written(self):
        with piped_session(spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                ctx = session.start_thinking()
                before = await settled_renders(session)
                await asyncio.sleep(0.3)
                assert session.app.render_counter == before

                ctx.append("hello\n")
                await wait_until(lambda: on_screen(session, "hello"))
                ctx.set_title("Renamed")
                await wait_until(lambda: on_screen(session, "Renamed"))

            await run_with(session, lambda text: None, script)

    async def test_a_write_from_a_thread_shows(self):
        with piped_session(spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                ctx = session.start_thinking()
                await settled_renders(session)
                writer = threading.Thread(target=ctx.append, args=("from a thread\n",))
                writer.start()
                writer.join()
                await wait_until(lambda: on_screen(session, "from a thread"))

            await run_with(session, lambda text: None, script)

    async def test_a_box_fed_by_a_callback_is_polled_while_open(self):
        chunks: list[str] = []
        with piped_session(spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                ctx = session.start_thinking(lambda: "".join(chunks))
                await settled_renders(session, quiet=0.05)  # still polling: settles only between polls
                chunks.append("polled\n")
                await wait_until(lambda: on_screen(session, "polled"))

                ctx.finish()
                before = await settled_renders(session)
                await asyncio.sleep(0.3)
                assert session.app.render_counter == before

            await run_with(session, lambda text: None, script)

    async def test_a_status_given_as_a_callable_is_polled(self):
        shown = ["one"]
        with piped_session(status_text=lambda: shown[-1]) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                await wait_until(lambda: on_screen(session, "one"))
                shown.append("two")
                await wait_until(lambda: on_screen(session, "two"))

            await run_with(session, lambda text: None, script)

    async def test_a_prompt_message_given_as_a_callable_is_polled(self):
        shown = ["one> "]
        with piped_session(message=lambda: shown[-1]) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                await wait_until(lambda: on_screen(session, "one>"))
                shown.append("two> ")
                await wait_until(lambda: on_screen(session, "two>"))

            await run_with(session, lambda text: None, script)

    async def test_fast_writes_are_capped_at_30_redraws_a_second(self):
        with piped_session(spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                ctx = session.start_thinking()
                before = await settled_renders(session)
                loop = asyncio.get_running_loop()
                start = loop.time()
                for i in range(60):
                    ctx.append(f"{i}\n")
                    await asyncio.sleep(0.005)
                elapsed = loop.time() - start
                renders = await settled_renders(session) - before
                assert renders <= elapsed * 30 + 3

            await run_with(session, lambda text: None, script)


class TestPromptRows:
    """The prompt's last line starts the input's row and wraps with it, as
    a shell's prompt does; lines before it get rows of their own."""

    @staticmethod
    async def _rows_after_typing(text: str, **kwargs: Any) -> list[str]:
        """The rows of the input area (between the separators) once ``text``
        is typed, in an 80-column terminal."""
        rows: list[list[str]] = []
        with piped_session(rows=12, **kwargs) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text(text)
                await wait_until(lambda: session._default_buffer.text == text)
                await settled_renders(session)
                rows.append(screen_rows(session))

            await run_with(session, lambda text: None, script)
        top, bottom = [i for i, row in enumerate(rows[0]) if row.startswith("────")][:2]
        return rows[0][top + 1:bottom]

    async def test_input_shows_after_a_prompt_wider_than_the_terminal(self):
        prompt = "/home/someone/projects/" + "a-long-directory-name/" * 3 + "and-a-deeper-one/src > "
        rows = await self._rows_after_typing("typed-draft", message=prompt)
        assert rows == [prompt[:80], prompt[80:] + "typed-draft"]

    async def test_input_wraps_under_its_first_character_after_a_short_prompt(self):
        rows = await self._rows_after_typing("x" * 100, message=">>> ")
        assert rows == [">>> " + "x" * 76, " " * 4 + "x" * 24]

    async def test_input_wraps_to_the_left_edge_after_a_prompt_over_half_the_width(self):
        """Lined up under a prompt that long, the input would have little
        room on each row: the rows it wraps onto start at the left edge."""
        prompt = "p" * 39 + "> "
        rows = await self._rows_after_typing("y" * 60, message=prompt)
        assert rows == [prompt + "y" * 39, "y" * 21]

    async def test_input_follows_the_last_line_of_a_multi_line_prompt(self):
        rows = await self._rows_after_typing("draft", message="line one\nline two\n>>> ")
        assert rows == ["line one", "line two", ">>> draft"]

    async def test_a_prompt_line_wider_than_the_terminal_wraps_above_the_input(self):
        rows = await self._rows_after_typing("draft", message="w" * 100 + "\n> ")
        assert rows == ["w" * 80, "w" * 20, "> draft"]


class TestThinkingBoxesOnScreen:
    """Thinking boxes as drawn above the prompt."""

    async def test_ctrl_t_shows_the_lines_a_long_box_hides(self):
        """A box longer than thinking_max_lines (15) keeps its newest lines
        under a hint naming the rest; Ctrl+T shows them all."""
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                box = session.start_thinking()
                box.append("\n".join(f"line {i:02}" for i in range(30)))
                await wait_until(lambda: first_line_shown(session) == 16)
                assert on_screen(session, "+16 earlier lines... ctrl-t to expand"), screen_lines(session)

                inp.send_text(CTRL_T)
                await wait_until(lambda: first_line_shown(session) == 0)
                assert on_screen(session, "line 29"), screen_lines(session)
                assert not on_screen(session, "earlier lines"), screen_lines(session)

            await run_with(session, lambda text: None, script)

    async def test_a_higher_order_box_sits_closer_to_the_prompt(self):
        """Higher order = closer to the prompt, whichever box opened first."""
        with piped_session(spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                tasks = session.start_thinking(title="Tasks", order=100)
                tasks.append("○ Download\n")
                step = session.start_thinking(title="Step 1")
                step.append("20% complete\n")
                await wait_until(lambda: on_screen(session, "○ Download") and on_screen(session, "20% complete"))

                lines = screen_lines(session)
                prompt, _ = prompt_and_status_rows(session)
                # The order=0 box, the order=100 box, the prompt's separator, the prompt.
                above = lines[prompt - 5:prompt - 1]
                assert "Step 1" in above[0] and above[1] == "20% complete", lines
                assert "Tasks" in above[2] and above[3] == "○ Download", lines

            await run_with(session, lambda text: None, script)

    async def test_a_line_longer_than_the_box_shows_its_newest_words(self):
        """A streamed paragraph overflowing a 3-row box: its end shows, and
        words appended to it appear."""
        with piped_session(rows=20, columns=40, spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                box = session.start_thinking(max_lines=3)
                box.append(" ".join(f"w{i:02}" for i in range(40)))
                await wait_until(lambda: on_screen(session, "w39"))
                assert on_screen(session, "+1 earlier line... ctrl-t to expand"), screen_lines(session)

                box.append(" NEW")
                await wait_until(lambda: on_screen(session, "NEW"))

            await run_with(session, lambda text: None, script)

    async def test_boxes_that_dont_fit_are_left_off_the_top(self):
        """Five titled boxes take ten rows; a 12-row terminal has eight for
        them. The prompt and the status bar keep their rows, and the box
        farthest from the prompt is left off, as if scrolled off the screen."""
        with piped_session(rows=12, spinner=None, status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                boxes = [session.start_thinking(title=f"Box {i}") for i in range(5)]
                for i, box in enumerate(boxes):
                    box.append(f"line {i}\n")
                await wait_until(lambda: on_screen(session, "line 4"))
                lines = screen_lines(session)
                assert not on_screen(session, "too small"), lines
                prompt, status = prompt_and_status_rows(session)
                assert lines[status] == "READY", lines
                assert not on_screen(session, "Box 0"), lines
                for i in range(1, 5):
                    assert on_screen(session, f"Box {i}") and on_screen(session, f"line {i}"), lines
                for box in boxes:
                    box.finish(echo=False)

            await run_with(session, lambda text: None, script)

    @pytest.mark.parametrize("rows", [4, 5])
    async def test_the_prompt_keeps_its_row_however_short_the_terminal(self, rows: int):
        """Four rows: the separators, the prompt and the status bar, and
        no room for a box; five: still none (a titled box takes two)."""
        with piped_session(rows=rows, spinner=None, status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                box = session.start_thinking(title="Work")
                box.append("step 1\nstep 2\n")
                inp.send_text("typed")
                await wait_until(lambda: on_screen(session, "typed"))
                assert on_screen(session, "READY"), screen_lines(session)
                box.finish(echo=False)

            await run_with(session, lambda text: None, script)

    async def test_boxes_that_fit_all_show(self):
        with piped_session(rows=40, spinner=None) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                boxes = [session.start_thinking(title=f"Box {i}") for i in range(5)]
                for i, box in enumerate(boxes):
                    box.append(f"line {i}\n")
                await wait_until(lambda: on_screen(session, "line 4"))
                for i in range(5):
                    assert on_screen(session, f"Box {i}") and on_screen(session, f"line {i}"), screen_lines(session)
                for box in boxes:
                    box.finish(echo=False)

            await run_with(session, lambda text: None, script)


class TestInputLoopLifetime:
    async def test_app_exits_when_input_loop_ends(self):
        """If the input loop stops (here: a sync handler raising
        KeyboardInterrupt), the app must exit instead of lingering as a
        zombie that echoes input nobody reads."""

        def handler(text: str) -> None:
            raise KeyboardInterrupt

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("boom" + ENTER)
                await asyncio.wait_for(asyncio.shield(run), timeout=2)

            await run_with(session, handler, script)

    async def test_a_question_a_task_asks_gets_the_next_line_then_the_loop_goes_on(self):
        """A handler starts a task that asks with prompt_async() (a confirm
        flow, say), then returns. The task asked first: the next line is its
        answer, and the line after it goes to the handler."""
        handled: list[str] = []
        answers: list[str] = []

        async def confirm() -> None:
            answers.append(await session.prompt_async())

        async def handler(text: str) -> None:
            handled.append(text)
            if text == "/deploy":
                asyncio.ensure_future(confirm())
                await asyncio.sleep(0.05)  # the task asks before the handler returns

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("/deploy" + ENTER)
                await wait_until(lambda: handled == ["/deploy"])
                await asyncio.sleep(0.1)  # the handler returns; the loop asks
                assert not run.done()
                inp.send_text("yes" + ENTER)
                await wait_until(lambda: answers == ["yes"])
                await wait_until(lambda: waiting_for_input(session))  # the loop asks again
                inp.send_text("next" + ENTER)
                await wait_until(lambda: handled == ["/deploy", "next"])
                assert echoed_inputs(session) == ["/deploy", "yes", "next"]

            await run_with(session, handler, script)

    async def test_ctrl_d_while_a_task_asks_ends_its_question_and_the_loop(self):
        answers: list[str] = []

        async def confirm() -> None:
            try:
                answers.append(await session.prompt_async())
            except EOFError:
                answers.append("EOF")

        returned: list[str] = []

        async def handler(text: str) -> None:
            asyncio.ensure_future(confirm())
            await asyncio.sleep(0.05)
            returned.append(text)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("/deploy" + ENTER)
                # The task asks and the handler returns: Ctrl+D while the
                # handler still ran would stop nothing (a fixed sleep lost
                # that race on a slow CI runner).
                await wait_until(
                    lambda: returned == ["/deploy"]
                    and waiting_for_input(session)
                    and not session._query_running()
                )
                inp.send_text(CTRL_D)
                await asyncio.wait_for(asyncio.shield(run), 2)  # returns, no error
                assert answers == ["EOF"]

            await run_with(session, handler, script)


class TestQuickStart:
    """The README's Quick Start: a handler registered with @session.on_input
    serves run_async() called with no handler."""

    async def test_a_handler_registered_with_on_input_answers_each_line(self):
        with piped_session() as (session, inp):

            @session.on_input
            async def handle(text: str) -> None:
                session.add_response(f"You said: {text}")

            run = asyncio.create_task(session.run_async())
            try:
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("hello" + ENTER)
                await wait_until(lambda: "You said: hello\n" in transcript_texts(session._display))
            finally:
                session.exit()
                await asyncio.wait_for(run, timeout=2)

    async def test_run_async_takes_a_falsy_callable_as_the_handler(self):
        """It was taken for no handler: `handler or registered`."""
        class Handler:
            def __init__(self) -> None:
                self.lines: list[str] = []

            def __call__(self, text: str) -> None:
                self.lines.append(text)

            def __bool__(self) -> bool:
                return False

        handler = Handler()
        with piped_session() as (session, inp):
            session.on_input(lambda text: None)  # never called
            run = asyncio.create_task(session.run_async(handler))
            try:
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("hello" + ENTER)
                await wait_until(lambda: handler.lines == ["hello"])
            finally:
                session.exit()
                await asyncio.wait_for(run, timeout=2)

    @pytest.mark.parametrize("register", [False, True], ids=["run_async(42)", "on_input(42)"])
    async def test_a_handler_that_isnt_callable_raises_type_error(self, register):
        """Each was taken, and every line then failed in the handler."""
        with piped_session() as (session, _):
            if register:
                with pytest.raises(TypeError, match=r"^on_input\(\) takes a function, got 42$"):
                    session.on_input(42)  # type: ignore[type-var]
                assert session._input_handler is None
            else:
                with pytest.raises(TypeError, match=r"^run_async\(\) takes a function, got 42$"):
                    # Bounded: it ran the app, waiting for a line.
                    await asyncio.wait_for(session.run_async(42), timeout=2)  # type: ignore[arg-type]
                assert not session.app.is_running

    async def test_run_async_with_no_handler_at_all_raises(self):
        with piped_session() as (session, inp), pytest.raises(ValueError, match="No handler provided"):
            await asyncio.wait_for(session.run_async(), timeout=2)


class TestHandlerErrors:
    """A handler that raises: its error line shows, and the session goes on."""

    @pytest.mark.parametrize("is_async", [True, False], ids=["async", "sync"])
    async def test_the_error_shows_and_the_next_line_still_arrives(self, is_async: bool):
        delivered: list[str] = []

        def work(text: str) -> None:
            if text == "boom":
                raise KeyError("x")
            delivered.append(text)

        async def async_work(text: str) -> None:
            work(text)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("boom" + ENTER)
                await wait_until(
                    lambda: "[ERROR] Handler error: KeyError: 'x'\n" in transcript_texts(session._display)
                )
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("next" + ENTER)
                await wait_until(lambda: delivered == ["next"])

            await run_with(session, async_work if is_async else work, script)


class _FullDisk(InMemoryHistory):
    """A history backend whose store fails, as a FileHistory does once its
    directory is gone or the disk is full."""

    def store_string(self, string: str) -> None:
        raise OSError(28, "No space left on device")


class TestAHistoryThatFails:
    """The history backend is the app's (FileHistory, say): when storing a
    line fails, the line still runs, and the input loop goes on. The
    failure is logged, and said once. (It stopped the session, and the
    lines queued behind it never ran.)"""

    async def test_lines_typed_at_the_prompt_still_run(self, caplog: pytest.LogCaptureFixture):
        delivered: list[str] = []

        with piped_session(history=_FullDisk()) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("one" + ENTER)
                await wait_until(lambda: delivered == ["one"] and waiting_for_input(session))
                inp.send_text("two" + ENTER)
                await wait_until(lambda: delivered == ["one", "two"] and waiting_for_input(session))
                warnings = [t for t in transcript_texts(session._display) if t.startswith("[WARN]")]
                assert warnings == [
                    "[WARN] The input history couldn't save a line: "
                    "OSError: [Errno 28] No space left on device\n"
                ]
                await settled_renders(session)  # the prompt reloads its history as it's redrawn
                inp.send_text(UP)  # the session's own lines are still recalled
                await wait_until(lambda: session._default_buffer.text == "two")

            with caplog.at_level(logging.ERROR, logger="thinking_prompt"):
                await run_with(session, delivered.append, script)
        assert [r.exc_info[0] for r in caplog.records if r.exc_info] == [OSError, OSError]

    async def test_queued_lines_still_run(self):
        delivered: list[str] = []
        release = asyncio.Event()

        async def handler(text: str) -> None:
            delivered.append(text)
            if text == "one":
                await release.wait()

        with piped_session(history=_FullDisk(), input_while_busy="queue") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("one" + ENTER)
                await wait_until(lambda: delivered == ["one"])
                inp.send_text("two" + ENTER + "three" + ENTER)
                await wait_until(lambda: list(session._queued) == ["two", "three"])
                release.set()
                await wait_until(lambda: delivered == ["one", "two", "three"] and waiting_for_input(session))
                assert echoed_inputs(session) == ["one", "two", "three"]

            await run_with(session, handler, script)


class TestWhatEnterRecords:
    """A submitted line is echoed into the transcript and added to the input
    history (↑ recalls it). A blank line is neither; echo_input=False drops
    only the echo. The handler gets the line either way."""

    @pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "spaces"])
    async def test_a_blank_line_reaches_the_handler_unrecorded(self, blank: str):
        delivered: list[str] = []

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("first" + ENTER)
                await wait_until(lambda: delivered == ["first"] and waiting_for_input(session))
                inp.send_text(blank + ENTER)
                await wait_until(lambda: delivered == ["first", blank] and waiting_for_input(session))
                assert echoed_inputs(session) == ["first"]
                await settled_renders(session)  # the prompt reloads its history as it's redrawn
                inp.send_text(UP)  # the line before the blank one
                await wait_until(lambda: session._default_buffer.text == "first")

            await run_with(session, delivered.append, script)

    async def test_without_echo_a_line_still_reaches_the_input_history(self):
        delivered: list[str] = []

        with piped_session(echo_input=False) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("secret" + ENTER)
                await wait_until(lambda: delivered == ["secret"] and waiting_for_input(session))
                assert echoed_inputs(session) == []
                await settled_renders(session)  # the prompt reloads its history as it's redrawn
                inp.send_text(UP)
                await wait_until(lambda: session._default_buffer.text == "secret")

            await run_with(session, delivered.append, script)


class TestTypeAhead:
    async def test_second_line_in_same_read_is_not_lost(self):
        """Two lines arriving in one read: the second must not be echoed
        and then dropped. It stays in the buffer until the session is ready
        for input again."""
        delivered: list[str] = []

        async def handler(text: str) -> None:
            delivered.append(text)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("first" + ENTER + "second" + ENTER)
                await wait_until(lambda: delivered == ["first"] and waiting_for_input(session))
                assert echoed_inputs(session) == delivered
                assert session._default_buffer.text == "second"

                inp.send_text(ENTER)
                await wait_until(lambda: delivered == ["first", "second"])
                assert echoed_inputs(session) == delivered

            await run_with(session, handler, script)


class TestInputWhileBusy:
    async def test_enter_while_handler_runs_keeps_the_draft(self):
        """Enter while a handler is running is refused: the draft stays in
        the buffer (not cleared, not echoed) and can be submitted later."""
        delivered: list[str] = []
        release = asyncio.Event()

        async def handler(text: str) -> None:
            delivered.append(text)
            if text == "slow":
                await release.wait()

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("slow" + ENTER)
                await wait_until(lambda: delivered == ["slow"])
                inp.send_text("next" + ENTER + "!")  # "!" goes on the draft Enter left
                await wait_until(lambda: session._default_buffer.text == "next!")
                assert echoed_inputs(session) == ["slow"]

                release.set()
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text(ENTER)
                await wait_until(lambda: delivered == ["slow", "next!"])
                assert session._input_history.get_strings()[-2:] == ["slow", "next!"]

            await run_with(session, handler, script)


class TestBusyHint:
    """The "Busy" status hint is temporary: once input is accepted again the
    previous status returns — unless something set a new status meanwhile."""

    async def test_busy_hint_clears_when_input_is_accepted_again(self):
        release = asyncio.Event()

        async def handler(text: str) -> None:
            await release.wait()

        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("slow" + ENTER)
                await wait_until(lambda: session._foreground is not None)
                inp.send_text("x" + ENTER)
                await wait_until(lambda: session._status_now() == session._BUSY_STATUS)

                release.set()
                await wait_until(lambda: waiting_for_input(session))
                assert session._status_now() == "READY"

            await run_with(session, handler, script)

    async def test_the_status_returns_after_enter_is_pressed_twice(self):
        release = asyncio.Event()

        async def handler(text: str) -> None:
            await release.wait()

        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("slow" + ENTER)
                await wait_until(lambda: session._foreground is not None)
                inp.send_text("x" + ENTER)
                await wait_until(lambda: on_screen(session, "Busy — press Ctrl+C to cancel"))
                inp.send_text(ENTER + "!")  # "!" goes on the draft once Enter is refused again
                await wait_until(lambda: session._default_buffer.text == "x!")

                release.set()
                await wait_until(lambda: waiting_for_input(session))
                assert session._status_now() == "READY"
                await wait_until(lambda: on_screen(session, "READY"))

            await run_with(session, handler, script)

    async def test_status_set_while_busy_is_kept(self):
        release = asyncio.Event()

        async def handler(text: str) -> None:
            await release.wait()
            session.status_text = "DONE"

        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("slow" + ENTER)
                await wait_until(lambda: session._foreground is not None)
                inp.send_text("x" + ENTER)
                await wait_until(lambda: session._status_now() == session._BUSY_STATUS)

                release.set()
                await wait_until(lambda: waiting_for_input(session))
                assert session._status_now() == "DONE"

            await run_with(session, handler, script)


BACKGROUND_HINT = "Background work is running — Ctrl+D exits"


async def _indexing(
    session: ThinkingPromptSession, opened: asyncio.Event, gate: asyncio.Event
) -> None:
    """A background task's box: open until ``gate`` is set."""
    async with session.thinking(title="Indexing") as box:
        box.append("indexed 1\n")
        opened.set()
        await gate.wait()


class TestBackgroundHint:
    """Ctrl+C at an idle prompt leaves a live task's box and doesn't exit;
    a status hint says how to, while a box is open."""

    async def test_ctrl_c_leaves_the_box_and_shows_the_hint_until_it_ends(self):
        opened, gate = asyncio.Event(), asyncio.Event()
        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: on_screen(session, BACKGROUND_HINT))
                assert session.is_thinking and not run.done()
                assert "Operation cancelled...\n" not in transcript_texts(session._display)

                gate.set()
                await asyncio.wait_for(task, 2)
                await wait_until(lambda: on_screen(session, "READY"))
                assert session._status_now() == "READY"

            await run_with(session, lambda text: None, script)

    async def test_ctrl_c_again_keeps_the_hint_and_the_app(self):
        opened, gate = asyncio.Event(), asyncio.Event()
        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: on_screen(session, BACKGROUND_HINT))
                inp.send_text(CTRL_C + "x")  # "x" lands once the second Ctrl+C is handled
                await wait_until(lambda: session._default_buffer.text == "x")
                assert not run.done() and session.is_thinking
                assert session._status_now() == BACKGROUND_HINT
                assert "Operation cancelled...\n" not in transcript_texts(session._display)
                gate.set()
                await asyncio.wait_for(task, 2)

            await run_with(session, lambda text: None, script)

    async def test_the_hint_clears_when_input_is_accepted(self):
        opened, gate, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        delivered: list[str] = []

        async def handler(text: str) -> None:
            delivered.append(text)
            await release.wait()

        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: session._status_now() == BACKGROUND_HINT)
                inp.send_text("next" + ENTER)
                await wait_until(lambda: delivered == ["next"])
                assert session._status_now() == "READY"  # while the handler still runs
                assert session.is_thinking  # the job's box is still open
                release.set()
                gate.set()
                await asyncio.wait_for(task, 2)

            await run_with(session, handler, script)

    async def test_a_status_set_while_the_hint_shows_wins(self):
        opened, gate = asyncio.Event(), asyncio.Event()
        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: session._status_now() == BACKGROUND_HINT)
                session.status_text = "INDEXING 50%"
                gate.set()
                await asyncio.wait_for(task, 2)
                await wait_until(lambda: on_screen(session, "INDEXING 50%"))
                assert session._status_now() == "INDEXING 50%"

            await run_with(session, lambda text: None, script)

    async def test_a_callable_status_comes_back_after_the_hint(self):
        opened, gate = asyncio.Event(), asyncio.Event()
        shown = ["one"]
        with piped_session(status_text=lambda: shown[-1]) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                inp.send_text(CTRL_C)
                await wait_until(lambda: on_screen(session, BACKGROUND_HINT))
                shown.append("two")
                gate.set()
                await asyncio.wait_for(task, 2)
                await wait_until(lambda: on_screen(session, "two"))

            await run_with(session, lambda text: None, script)


@contextmanager
def recorded_session(
    **kwargs: Any,
) -> Iterator[tuple[ThinkingPromptSession, PipeInput, _RecordingOutput]]:
    """A piped session whose output keeps what's written to it: the frames
    and what's printed above them."""
    output = _RecordingOutput(40)
    with create_pipe_input() as inp, create_app_session(input=inp, output=output):
        yield ThinkingPromptSession(**kwargs), inp, output


def done_frame(session: ThinkingPromptSession) -> list[str]:
    """The frame the app draws as it exits, drawn now. prompt_toolkit draws
    the last frame with is_done true, then resets its renderer, so it can't
    be read afterwards: draw it once more with is_done patched true."""
    with set_app(session.app), patch.object(
        Application, "is_done", new_callable=PropertyMock, return_value=True
    ):
        session.app.renderer.render(session.app, session.app.layout)
    return [line for line in screen_lines(session) if line]


class TestExit:
    """The app's last frame leaves out the boxes and the status bar; open
    boxes are echoed once, below it."""

    async def test_a_box_echoed_at_exit_is_cut_at_the_terminals_width(self):
        """The app is gone by then: the rows are still the terminal's."""
        paragraph = " ".join(f"w{i:03d}" for i in range(200))
        with piped_session(rows=20, columns=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                session.start_thinking(max_lines=3).append(paragraph)
        rows = [paragraph[i:i + 40] for i in range(0, len(paragraph), 40)]
        assert transcript_texts(session._display)[-1] == "...\n" + "".join(rows[-3:]) + "\n"

    async def test_the_last_frame_leaves_out_the_boxes_and_the_status_bar(self):
        opened, gate = asyncio.Event(), asyncio.Event()
        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                await wait_until(lambda: on_screen(session, "indexed 1"))

                frame = done_frame(session)

                assert any(line.startswith(">>>") for line in frame)
                for text in ("Indexing", "indexed 1", "READY"):
                    assert not any(text in line for line in frame), frame
                gate.set()
                await asyncio.wait_for(task, 2)

            await run_with(session, lambda text: None, script)

    async def test_a_box_the_apps_task_opened_is_echoed_after_exit(self):
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text(CTRL_D)
                await asyncio.wait_for(run, 2)
                assert not session.is_thinking
                transcript = transcript_texts(session._display)
                assert sum("starting up" in text for text in transcript) == 1

            await run_with(
                session, lambda text: None, script,
                before_run=lambda: session.start_thinking().append("starting up\n"),
            )

    async def test_a_live_tasks_box_is_left_to_it_and_printed_once(self):
        """Exit leaves a live task's box to the task, and its lines reach the
        terminal once: not in the last frame and again when the task ends."""
        opened, gate = asyncio.Event(), asyncio.Event()
        with recorded_session() as (session, inp, output):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(_indexing(session, opened, gate))
                await asyncio.wait_for(opened.wait(), 2)
                await wait_until(lambda: "indexed 1" in output.text())
                mark = len(output.written)
                inp.send_text(CTRL_D)
                await asyncio.wait_for(run, 2)
                assert session.is_thinking  # left to its task
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                assert "".join(output.written[mark:]).count("indexed 1") == 1

            await run_with(session, lambda text: None, script)

    async def test_a_box_its_task_leaves_open_is_printed_once_when_the_task_ends(self):
        """A box from start_thinking() isn't ended by cancelling its task:
        exit leaves it to the task, and it's ended once the task ends."""
        opened = asyncio.Event()

        async def watch() -> None:
            session.start_thinking(title="Watching").append("watched 1\n")
            opened.set()
            await asyncio.sleep(3600)

        with recorded_session() as (session, inp, output):

            async def script(run: asyncio.Task[None]) -> None:
                task = asyncio.create_task(watch())
                await asyncio.wait_for(opened.wait(), 2)
                await wait_until(lambda: "watched 1" in output.text())
                mark = len(output.written)
                inp.send_text(CTRL_D)
                await asyncio.wait_for(run, 2)
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                await wait_until(lambda: not session.is_thinking)
                assert "".join(output.written[mark:]).count("watched 1") == 1
                transcript = transcript_texts(session._display)
                assert sum("watched 1" in text for text in transcript) == 1

            await run_with(session, lambda text: None, script)

    async def test_exit_while_a_handler_runs_echoes_its_box_once(self):
        """Guard: the handler's cleanup echoes its box; the exit step after
        it finds nothing left to end."""

        async def handler(text: str) -> None:
            async with session.thinking() as box:
                box.append("working\n")
                await asyncio.sleep(3600)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: session.is_thinking)
                session.exit()
                await asyncio.wait_for(run, 2)
                transcript = transcript_texts(session._display)
                assert sum("working" in text for text in transcript) == 1
                assert not session.is_thinking

            await run_with(session, handler, script)


class TestCtrlDInDialog:
    async def test_ctrl_d_in_dialog_text_field_deletes_char(self):
        """Ctrl+D while editing a dialog text field is emacs delete-char;
        it must not exit the session (the main prompt being empty is
        irrelevant when it doesn't have focus)."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(
                await session.show_dialog(settings_form([TextField(key="name", label="Name", default="abc")]))
            )

        with piped_session() as (session, inp):

            def editing() -> bool:
                dm = session._dialog_manager
                opening = dm._opening if dm else None
                return opening is not None and opening.dialog._form.controls[0].is_editing

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(editing)
                inp.send_text(CTRL_A + CTRL_D)
                await asyncio.sleep(0.1)
                assert not run.done(), "Ctrl+D in a dialog must not exit the app"
                inp.send_text(ENTER)
                await wait_until(lambda: not editing())
                inp.send_text(TAB + ENTER)
                await wait_until(lambda: results == [{"name": "bc"}])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("draft", ["", "draft"])
    async def test_ctrl_d_at_prompt_still_follows_readline_rules(self, draft: str):
        """Regression guard: at the main prompt, Ctrl+D exits only on an
        empty line."""

        async def handler(text: str) -> None:
            pass

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text(draft + CTRL_D + "!")  # "!" shows on the draft unless the app exited
                await wait_until(lambda: run.done() or session._default_buffer.text == draft + "!")
                assert run.done() is (draft == "")

            await run_with(session, handler, script)


class TestTheAppsOwnKeys:
    """The README's Stability promises two ways into the app: key bindings
    added to session.app.key_bindings, and the input buffer by its name."""

    F2 = "\x1bOQ"

    async def test_a_binding_added_to_app_key_bindings_works_everywhere(self):
        """At the prompt, while a handler runs and in a dialog, and added
        after a dialog was shown (the first dialog swapped app.key_bindings
        for a merged object without add())."""
        fired: list[str] = []
        release = asyncio.Event()

        async def handler(text: str) -> None:
            if text == "dialog":
                await session.yes_no_dialog("Sure?", "Really?")
            elif text == "wait":
                await release.wait()

        def bind(key: str) -> None:
            session.app.key_bindings.add(key)(lambda event: fired.append(key))

        with piped_session() as (session, inp):
            bind("f2")

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("dialog" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(self.F2)
                await wait_until(lambda: fired == ["f2"])
                inp.send_text(ENTER)
                await wait_until(lambda: waiting_for_input(session))
                bind("c-r")  # after a dialog was shown
                inp.send_text("\x12")
                await wait_until(lambda: fired == ["f2", "c-r"])
                inp.send_text("wait" + ENTER)
                await wait_until(lambda: session._query_running())
                inp.send_text("\x12" + self.F2)
                await wait_until(lambda: fired == ["f2", "c-r", "c-r", "f2"])
                release.set()

            await run_with(session, handler, script)

    async def test_a_dialogs_own_keys_come_first_even_over_later_bindings(self):
        """A binding added after the first dialog outranked the dialog's
        own: an Escape the app bound at the prompt no longer closed a
        dialog."""
        fired: list[str] = []
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(Dialog("T", "B", [ButtonConfig("OK", result="ok")])))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("first" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["ok"] and waiting_for_input(session))
                session.app.key_bindings.add("escape")(lambda event: fired.append("escape"))
                inp.send_text("second" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == ["ok", None], timeout=3)
                assert fired == []
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text(ESCAPE)  # at the prompt: the app's
                await wait_until(lambda: fired == ["escape"], timeout=3)

            await run_with(session, handler, script)

    async def test_the_input_buffer_is_found_by_its_name(self):
        from prompt_toolkit.enums import DEFAULT_BUFFER

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                buffer = session.app.layout.get_buffer_by_name(DEFAULT_BUFFER)
                inp.send_text("draft")
                await wait_until(lambda: buffer.text == "draft")
                buffer.text = "set by the app"
                inp.send_text(ENTER)
                await wait_until(lambda: delivered == ["set by the app"])

            delivered: list[str] = []
            await run_with(session, delivered.append, script)


class TestKeysTypedAsADialogOpens:
    """A dialog takes no key until it has been drawn, and ignores the keys
    that answer it until 0.4 s pass with no key after its first draw:
    nobody answers what they haven't seen.
    (Keys used to reach it at once: a sentence typed on while an approval
    opened pressed its focused button.)"""

    SETTLE = 0.3

    @pytest.fixture(autouse=True)
    def _settle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The suite sets 0 (conftest); these tests time the real thing.
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", self.SETTLE)

    @pytest.mark.parametrize(("placement", "typed"), [("box", "fix the tests"), ("inline", "use 2 workers")])
    async def test_keys_read_before_the_first_draw_are_dropped(self, placement: str, typed: str):
        answers: list[Any] = []

        async def handler(text: str) -> None:
            inp.send_text(typed)  # the user types on while...
            time.sleep(0.05)  # ...a blocking call holds the loop
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(0.1)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(self.SETTLE)  # the user stops, reads it, answers
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_typing_that_goes_on_after_the_draw_is_dropped_until_a_pause(self, placement: str):
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                for key in " and 2 more" + ENTER:  # typing on, under the settle time apart
                    inp.send_text(key)
                    await asyncio.sleep(self.SETTLE / 4)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize(("placement", "key", "delay"), [
        ("box", ENTER, 0.05), ("box", " ", 0.15), ("inline", ENTER, 0.05), ("inline", "2", 0.15),
    ])
    async def test_answering_keys_wait_the_quiet_time_after_the_first_draw(
        self, placement: str, key: str, delay: float
    ):
        """R5-1a (p01): after a pause, a key 50-150 ms after the draw answered unseen."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)  # the work: the user waits
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(delay)  # the dialog is up, but not read yet
                mark = counter.count
                inp.send_text(key)
                await counter.reaches(mark + 1)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(self.SETTLE * 1.5)  # the user reads it, answers
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_typing_through_a_held_first_draw_doesnt_answer_it(self, placement: str):
        """R5-1b: the loop held at the first draw (a big body, a blocking task) made
        the typing that went on meanwhile look like a pause."""
        answers: list[Any] = []
        typed = "fix the tests "

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)  # the user's pause
            at_own_draw(session, inp, typed, hold=self.SETTLE * 2)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                total = len("clean up" + ENTER) + len(typed)  # the typing may arrive before the first count
                await counter.reaches(total, timeout=3)
                inp.send_text(ENTER)  # the typing goes on
                await counter.reaches(total + 1)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    async def test_a_dialog_under_steady_output_becomes_available(self):
        """Guard (spec Q4): cursor replies after each print aren't keys."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        async def ticking() -> None:
            while True:
                session.add_system("tick")
                await asyncio.sleep(0.1)

        with create_pipe_input() as inp, create_app_session(input=inp, output=_CprOutput(inp)):
            session = ThinkingPromptSession()

            async def script(run: asyncio.Task[None]) -> None:
                ticks = asyncio.ensure_future(ticking())
                try:
                    inp.send_text("clean up" + ENTER)
                    await wait_until(lambda: dialog_rendered(session))
                    await asyncio.sleep(self.SETTLE * 1.5)
                    inp.send_text(ENTER)
                    await wait_until(lambda: answers == [True])
                finally:
                    ticks.cancel()
                    with suppress(asyncio.CancelledError):
                        await ticks

            await run_with(session, handler, script)

    async def test_a_paste_at_a_settling_dialog_is_dropped_whole(self):
        """Review Focus 3: a paste 50 ms after the draw landed in the
        dialog's focused text area; the gate drops it as one key."""
        area = TextArea()
        results: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)
            results.append(await session.show_dialog(Dialog("Note", area)))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert session.app.layout.has_focus(area)
                await asyncio.sleep(0.05)
                mark = counter.count
                inp.send_text("\x1b[200~yes\x1b[201~")
                await counter.reaches(mark + 1)  # one BracketedPaste key
                assert area.text == ""
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_typing_into_a_settling_dialogs_text_area_waits(self):
        """Review Focus 4."""
        area = TextArea()
        results: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)
            results.append(await session.show_dialog(
                Dialog("Note", area, [ButtonConfig("OK", result="ok")])
            ))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert session.app.layout.has_focus(area)
                await asyncio.sleep(0.05)
                mark = counter.count
                inp.send_text("abc")
                await counter.reaches(mark + 3)
                assert area.text == ""
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text("abc")
                await wait_until(lambda: area.text == "abc")
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_an_app_binding_waits_at_a_settling_dialog(self):
        """Review Focus 5: an app's own binding waits too. (An eager binding on
        a named key outranks the gate: prompt_toolkit ranks Keys.Any bindings
        below named ones, as an eager binding outranks a dialog's own keys.)"""
        answers: list[Any] = []
        fired: list[int] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):
            session.app.key_bindings.add("c-y")(lambda event: fired.append(1))
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(0.05)
                mark = counter.count
                inp.send_text("\x19")  # Ctrl+Y
                await counter.reaches(mark + 1)
                assert fired == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text("\x19")
                await wait_until(lambda: fired == [1])
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    async def test_an_eager_any_key_binding_added_later_waits_at_a_settling_dialog(self):
        """Review 6 (mutant D08): each show puts the key gate last among
        the app's bindings. Of two eager Keys.Any bindings the later wins:
        one the app added after the session was made acted at a settling
        dialog. (A non-eager binding never outranks the gate, eager.)"""
        answers: list[Any] = []
        typed: list[str] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):
            # Only at a dialog (at the prompt it would take "clean up"), and
            # only for one key, so the Enter that answers it reaches the dialog.
            session.app.key_bindings.add(
                Keys.Any, eager=True, filter=Condition(lambda: dialog_open(session) and not typed)
            )(lambda event: typed.append(event.data))
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(0.05)
                mark = counter.count
                inp.send_text("x")
                await counter.reaches(mark + 1)
                assert typed == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text("x")
                await wait_until(lambda: typed == ["x"])
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_moving_keys_go_through_while_it_settles(self, placement: str):
        """Only keys that can answer are dropped: dropped arrows left the
        focus where it was, and the Enter after a pause answered there
        (the user moved to No, and got Yes)."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(RIGHT if placement == "box" else DOWN)  # to No
                await asyncio.sleep(self.SETTLE / 3)
                inp.send_text(ENTER)  # too soon: dropped
                await asyncio.sleep(self.SETTLE / 3)
                assert answers == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [False])

            await run_with(session, handler, script)

    @pytest.mark.parametrize(("placement", "alt_key"), [("box", "\x1b[1;3C"), ("inline", "\x1b[1;3B")])
    async def test_an_alt_arrow_at_a_settling_dialog_moves_nothing(self, placement: str, alt_key: str):
        """R5-S5 (p8_alt_settle): the Escape was dropped alone and the arrow moved the focus to No."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            at_own_draw(session, inp, alt_key)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(len("go" + ENTER) + 2)  # then Escape and the arrow
                assert answers == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_choice_moved_to_while_it_settles_is_picked(self, placement: str):
        picks: list[Any] = []

        async def handler(text: str) -> None:
            picks.append(await session.choice_dialog("Pick", "Which?", ["alpha", "beta", "gamma"]))

        with piped_session(dialog_placement=placement) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN)
                await asyncio.sleep(self.SETTLE / 3)
                inp.send_text(DOWN)
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: picks == ["gamma"])

            await run_with(session, handler, script)

    async def test_typing_that_starts_before_the_first_draw_is_typing_going_on(self):
        """A dialog opened while nobody typed took the next key after its
        first draw, even when typing had started before it."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)  # the user waits...
            inp.send_text("a")  # ...then starts typing as it opens
            time.sleep(0.05)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(" ")  # the typing goes on
                await asyncio.sleep(self.SETTLE / 2)
                assert answers == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    async def test_keys_on_their_way_as_it_opens_are_typing_going_on(self):
        """Keys still on their way as it opened (an Escape the terminal
        held; on Windows, piped keys already parsed) were dropped without
        counting as typing: a Space right after the draw answered it."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(self.SETTLE * 1.5)  # the prompt idles...
            inp.send_text(ESCAPE)  # ...then a key, held as it opens
            await asyncio.sleep(0.05)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(" ")  # the typing goes on
                await asyncio.sleep(self.SETTLE / 2)
                assert answers == []
                await asyncio.sleep(self.SETTLE * 1.5)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    async def test_an_escape_pressed_before_it_opened_doesnt_cancel_it(self):
        """The terminal holds a lone Escape 0.5 s, and the prompt then waits
        for an Alt key: an Escape pressed at the prompt just before a
        dialog opened reached the dialog and closed it, unseen."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            await asyncio.sleep(0.2)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await asyncio.sleep(0.05)
                inp.send_text(ESCAPE)  # at the prompt, before the dialog
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(1.6)  # past both waits
                assert answers == []
                assert dialog_open(session)
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("steps", [
        [(0.2, ESCAPE), (0.5, UP), (0.75, ENTER)],
        [(0.2, ESCAPE), (0.5, "x")],
    ], ids=["escape-up-enter", "escape-letter"])
    async def test_an_escape_while_it_settles_is_a_key_read_at_once(
        self, monkeypatch: pytest.MonkeyPatch, placement: str, steps: list[tuple[float, str]]
    ):
        """Review 6 finding 2 (q09, q06): the terminal held a lone Escape
        0.5 s, and the dialog saw no key meanwhile. It became available
        with the Escape unseen; the Escape came with the next key, and
        they answered it (Escape, Up, Enter: Yes; Escape and a letter: No).
        While a dialog is open the hold is short: the Escape is read at
        once, and restarts the wait. (The real quiet time, 0.4 s: under
        0.3 s no timing leaves 0.1 s on each side.)"""
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 0.4)
        answers: list[Any] = []

        async def handler(text: str) -> None:
            keys_after_own_draw(session, inp, steps)
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session(dialog_placement=placement) as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(len("go" + ENTER) + len(steps), timeout=3)
                await wait_until(lambda: not session.app.key_processor.key_buffer)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(0.4 * 1.5)  # the user reads it, answers
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("escapable", [True, False], ids=["escapable", "ignores escape"])
    async def test_an_escape_read_just_after_the_quiet_time_settles_it_again(self, escapable: bool):
        """Review 7 finding 6: the terminal holds a lone Escape 0.05 s at a
        dialog: one pressed in the quiet time's last 0.05 s was read once
        the dialog was available. It closed the dialog, or at one that
        ignores Escape an Enter 0.1 s after it pressed the focused button,
        with no pause. It's dropped, and the dialog settles again."""
        answers: list[Any] = []
        dialog = Dialog(
            "Approve", "Run: rm -rf build/ ?",
            [ButtonConfig("Yes", result=True), ButtonConfig("No", result=False)],
            escapable=escapable, escape_result=False,
        )

        async def handler(text: str) -> None:
            answers.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                quiet = opening._timer._handle  # started by the draw
                assert quiet is not None
                mark = counter.count
                # Pressed 0.04 s before it's available: read 0.01 s after.
                asyncio.get_running_loop().call_at(quiet.when() - 0.04, inp.send_text, ESCAPE)
                await counter.reaches(mark + 1)
                await asyncio.sleep(0.1)
                inp.send_text(ENTER)
                await counter.reaches(mark + 2)
                assert answers == []
                assert dialog_open(session)
                await asyncio.sleep(0.5)  # the user reads it, answers
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])

            await run_with(session, handler, script)

    async def _fill_at_a_normal_pace(
        self, dialog: Dialog, keys: list[str], *, then: str = ""
    ) -> dict[str, Any]:
        """Once ``dialog`` is available, send ``keys`` 0.1 s apart, then
        after a pause (the user looks at the form) ``then``, if any; return
        its values once they're read. The dialog is left open by them (and
        then cancelled)."""
        results: list[Any] = []
        values: dict[str, Any] = {}

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)  # the user reads it
                mark = counter.count
                for key in keys:
                    inp.send_text(key)
                    await asyncio.sleep(0.1)
                sent = len(keys)
                if then:
                    await asyncio.sleep(self.SETTLE * 1.5)
                    inp.send_text(then)
                    sent += 1
                await counter.reaches(mark + sent)
                assert opening.is_open
                assert results == []
                values.update(dialog.values)
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)
        return values

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_two_text_fields_filled_at_a_normal_pace(self, placement: str):
        """Review 6 finding 1: once an edit ended the dialog settled again,
        and each key restarted the wait: the second field's Enter was
        dropped, its typing too. After an edit ends only the keys that
        close the dialog wait: Escape, and inline an action's digit."""
        ran: list[str] = []
        dialog = Dialog(
            "Name it",
            fields=[TextField("name", "Name", default="old"), TextField("other", "Other", default="keep")],
            buttons=[ButtonConfig("OK", handler=lambda: ran.append("OK")), ButtonConfig("Cancel")],
            placement=placement,
        )
        keys = [ENTER, *"alice", ENTER, DOWN, ENTER, *"bob", ENTER]
        values = await self._fill_at_a_normal_pace(dialog, keys)
        assert values == {"name": "oldalice", "other": "keepbob"}
        assert ran == []

    @pytest.mark.parametrize("move", [DOWN, TAB], ids=["down", "tab"])
    async def test_two_fields_typed_with_digits_at_a_normal_pace_inline(self, move: str):
        """Guard: after an edit ends an inline dialog's action digits wait;
        a digit typed into the next field's edit is the field's."""
        ran: list[str] = []
        dialog = Dialog(
            "Name it",
            fields=[TextField("name", "Name", default="v"), TextField("other", "Other", default="n")],
            buttons=[ButtonConfig("OK", handler=lambda: ran.append("OK")), ButtonConfig("Cancel")],
            placement="inline",
        )
        keys = [ENTER, *"1", ENTER, move, ENTER, *"22", ENTER]
        values = await self._fill_at_a_normal_pace(dialog, keys)
        assert values == {"name": "v1", "other": "n22"}
        assert ran == []

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_two_dropdowns_filled_at_a_normal_pace(self, placement: str):
        """Review 6 finding 1 (gate/repro.sh dropdowns): the second menu's
        Enter was dropped, the Down meant for its menu walked on to Deploy,
        and the Enter that would keep the size ran Deploy with a size never
        chosen."""
        ran: list[dict[str, Any]] = []
        dialog = Dialog(
            "Deploy",
            fields=[
                DropdownField("region", "Region", options=["us", "eu", "ap"], default="us"),
                DropdownField("size", "Size", options=["small", "medium", "large"], default="small"),
            ],
            placement=placement,
        )
        dialog.buttons = [
            ButtonConfig("Deploy", handler=lambda: ran.append(dict(dialog.values))),
            ButtonConfig("Cancel"),
        ]
        # Region: open, eu, keep. Size: open, medium; after a look, keep.
        keys = [ENTER, DOWN, ENTER, DOWN, ENTER, DOWN]
        values = await self._fill_at_a_normal_pace(dialog, keys, then=ENTER)
        assert ran == []
        assert values == {"region": "eu", "size": "medium"}

    async def _digit_after_an_edit(
        self, field: Field, steps: Callable[[ThinkingPromptSession, PipeInput, Dialog, KeyCounter], Awaitable[None]]
    ) -> tuple[bool, Any, dict[str, Any]]:
        """An inline settings form with ``field`` (1. Save, 2. Cancel),
        available: ``steps(session, inp, dialog, counter)`` drive it.
        Whether the show ended, what it returned (None if it didn't end), and
        the dialog's values once they're read."""
        dialog = settings_form([field], placement="inline")
        with piped_session() as (session, inp):
            async with session:
                show = asyncio.ensure_future(session.show_dialog(dialog))
                try:
                    await wait_until(lambda: dialog_rendered(session))
                    opening = dialog._opening
                    assert opening is not None
                    await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                    await steps(session, inp, dialog, KeyCounter(session))
                    await asyncio.sleep(0.1)
                    return show.done(), show.result() if show.done() else None, dict(dialog.values)
                finally:
                    if not show.done():
                        dialog.cancel()
                    await asyncio.wait_for(show, timeout=2)

    @staticmethod
    async def _type_new(inp: PipeInput, dialog: Dialog, counter: KeyCounter) -> None:
        """Edit the text field (Enter) and type "-new" in it."""
        inp.send_text(ENTER)
        await wait_until(dialog._is_editing)
        inp.send_text("-new")
        await counter.reaches(5)

    @pytest.mark.parametrize("gap", [None, 0.08], ids=["in the same read", "0.08 s later"])
    async def test_a_digit_right_after_an_edit_ends_runs_no_inline_action(self, gap: float | None):
        """The outside review's finding 7 (the user decided): on an inline
        dialog a digit typed right after an edit's Enter, as if still
        typing, ran the numbered action, here 1. Save. It waits, as an
        Escape does, for the quiet time from the edit's end."""

        async def steps(session, inp, dialog, counter):  # type: ignore[no-untyped-def]
            await self._type_new(inp, dialog, counter)
            if gap is None:
                inp.send_text(ENTER + "1")  # one read
            else:
                inp.send_text(ENTER)
                await asyncio.sleep(gap)
                inp.send_text("1")
            await counter.reaches(7)

        saved, _, values = await self._digit_after_an_edit(TextField("name", "Name", default="old"), steps)
        assert not saved
        assert values == {"name": "old-new"}  # the edit kept

    async def test_a_digit_a_pause_after_an_edit_ends_runs_its_action(self):
        """Guard: after the quiet time from the edit's end, 1 saves."""

        async def steps(session, inp, dialog, counter):  # type: ignore[no-untyped-def]
            await self._type_new(inp, dialog, counter)
            inp.send_text(ENTER)
            await wait_until(lambda: not dialog._is_editing())
            await asyncio.sleep(self.SETTLE * 2)
            inp.send_text("1")
            await counter.reaches(7)

        saved, result, values = await self._digit_after_an_edit(TextField("name", "Name", default="old"), steps)
        assert saved
        assert result == {"name": "old-new"}  # Save's, not a Cancel's
        assert values == {"name": "old-new"}

    async def test_a_digit_right_after_an_escape_ends_an_edit_runs_no_inline_action(self):
        """The outside review's finding 7: Escape, then 1 0.15 s later,
        saved the form with the old value."""

        async def steps(session, inp, dialog, counter):  # type: ignore[no-untyped-def]
            await self._type_new(inp, dialog, counter)
            inp.send_text(ESCAPE)
            await asyncio.sleep(0.15)
            inp.send_text("1")
            await counter.reaches(7)

        saved, _, values = await self._digit_after_an_edit(TextField("name", "Name", default="old"), steps)
        assert not saved
        assert values == {"name": "old"}  # the edit dropped

    async def test_a_digit_right_after_a_dropdown_pick_runs_no_inline_action(self):
        async def steps(session, inp, dialog, counter):  # type: ignore[no-untyped-def]
            inp.send_text(ENTER)
            await wait_until(dialog._is_editing)
            inp.send_text(DOWN)
            await counter.reaches(2)
            inp.send_text(ENTER + "1")  # one read
            await counter.reaches(4)

        field = DropdownField("model", "Model", options=["gpt-4o", "o1"], default="gpt-4o")
        saved, _, values = await self._digit_after_an_edit(field, steps)
        assert not saved
        assert values == {"model": "o1"}  # the pick kept

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_right_at_a_settling_checkbox_waits(self, placement: str):
        """Review 6 finding 4 (gate/repro.sh arrow): Right typed as a form
        opened (it moves between buttons, so it passes a settling dialog)
        flipped its checkbox unseen: a force push. A moving key that changes
        the focused field's value waits, as the keys that answer it do."""
        results: list[Any] = []
        dialog = Dialog(
            "Push",
            "Push the branch?",
            fields=[
                CheckboxField("force", "Force push (--force)", default=False),
                SelectField("remote", "Remote", options=["origin", "upstream", "prod"], default="origin"),
            ],
            buttons=[ButtonConfig("Push", result="push"), ButtonConfig("Cancel")],
            placement=placement,
        )

        async def handler(text: str) -> None:
            at_own_draw(session, inp, RIGHT)
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(len("go" + ENTER) + 1, timeout=3)  # then the Right
                assert dialog_open(session)
                assert dialog.values["force"] is False
                await asyncio.sleep(self.SETTLE * 1.5)  # the user reads it
                inp.send_text(RIGHT)
                await wait_until(lambda: dialog.values["force"] is True)
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_a_right_dropped_at_a_settling_checkbox_restarts_the_quiet_time(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A key that changes the focused field's value is dropped as a key
        that answers is, the quiet time starting again: a Right 0.4 s after
        the draw, and 0.35 s after it's read the dialog still settles, past
        the 0.6 s it would have. (A quiet time of 0.6 s leaves 0.15 s or
        more on each side; at 0.3 s the Right came 0.05 s before it ended.)"""
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 0.6)
        results: list[Any] = []
        dialog = Dialog(
            "Push",
            fields=[CheckboxField("force", "Force push (--force)", default=False)],
            buttons=[ButtonConfig("Push", result="push"), ButtonConfig("Cancel")],
        )

        async def handler(text: str) -> None:
            keys_after_own_draw(session, inp, [(0.4, RIGHT)])
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await counter.reaches(len("go" + ENTER) + 1, timeout=3)  # then the Right
                opening = dialog._opening
                assert opening is not None
                await asyncio.sleep(0.35)
                assert opening.state is scopes_module.State.ENTERED
                assert dialog.values["force"] is False
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    # Each moving key (_scopes._MOVING_KEYS) as a terminal sends it.
    MOVING = {
        Keys.Up: UP, Keys.Down: DOWN, Keys.Left: LEFT, Keys.Right: RIGHT,
        Keys.Home: "\x1b[H", Keys.End: "\x1b[F", Keys.PageUp: PGUP, Keys.PageDown: PGDN,
        Keys.Tab: TAB, Keys.BackTab: SHIFT_TAB,
    }

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_no_moving_key_changes_a_field_while_it_settles(
        self, monkeypatch: pytest.MonkeyPatch, placement: str
    ):
        """Review 6 finding 4: the keys that move pass a settling dialog,
        and a checkbox's or a select's Left and Right changed its value
        unseen. Every moving key, at every field type of a settling dialog:
        no value changes. (A moving key or a field type added later, a
        subclass of one of these included, fails it until it's walked.)"""
        # Settling throughout: no two keys here are that far apart.
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 5)
        assert set(self.MOVING) == scopes_module._MOVING_KEYS
        fields: list[Field] = [
            TextField("text", "Text", default="t"),
            CheckboxField("check", "Check", default=False),
            SelectField("select", "Select", options=["a", "b", "c"], default="b"),
            DropdownField("dropdown", "Dropdown", options=["a", "b", "c"], default="b"),
            ChecklistField("checklist", "Checklist", options=["a", "b"], default=["a"]),
            RadioField("radio", "Radio", options=["a", "b", "c"], default="b"),
            ChoiceField("choice", "Choice", options=["a", "b", "c"], default="b"),
        ]
        assert {type(field) for field in fields} == _subclasses(Field)
        results: list[Any] = []
        dialog = Dialog(
            "Every field", fields=fields, buttons=[ButtonConfig("OK", result="ok")], placement=placement
        )

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                before = dict(dialog.values)
                for control in dialog._form.controls:
                    for key, sent in self.MOVING.items():
                        session.app.layout.focus(control.start_stop())
                        mark = counter.count
                        inp.send_text(sent)
                        await counter.reaches(mark + 1)
                        assert opening.state is scopes_module.State.ENTERED  # read while it settled
                        assert dialog.values == before, (type(control.item).__name__, key)
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_up_and_down_move_the_focus_off_every_field_while_it_settles(
        self, monkeypatch: pytest.MonkeyPatch, placement: str
    ):
        """Review 7 finding 14 (mutant V07): only Left and Right change a
        checkbox's or a select's value (and nothing else's), so Up and Down
        move the focus off every field while the dialog settles, and change
        nothing. (Up and Down added to a field control's value_keys, or to
        the default, survived the suite.)"""
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 5)
        dialog = Dialog(
            "Fields",
            fields=[
                TextField("first", "First", default="t"),
                CheckboxField("check", "Check", default=False),
                SelectField("select", "Select", options=["a", "b", "c"], default="b"),
                DropdownField("dropdown", "Dropdown", options=["a", "b", "c"], default="b"),
                TextField("last", "Last", default="t"),
            ],
            buttons=[ButtonConfig("OK", result="ok")],
            placement=placement,
        )
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                before = dict(dialog.values)
                controls = dialog._form.controls
                for index, control in enumerate(controls):
                    for key, sent in ((DOWN, "down"), (UP, "up")):
                        if (sent == "up" and index == 0) or (sent == "down" and index == len(controls) - 1):
                            continue
                        stop = control.start_stop()
                        session.app.layout.focus(stop)
                        mark = counter.count
                        inp.send_text(key)
                        await counter.reaches(mark + 1)
                        assert opening.state is scopes_module.State.ENTERED  # read while it settled
                        assert session.app.layout.current_window is not stop, (type(control.item).__name__, sent)
                        assert dialog.values == before
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("key", ["shift-tab", "home", "end", "pageup", "pagedown"])
    async def test_the_other_moving_keys_move_while_it_settles(self, monkeypatch: pytest.MonkeyPatch, key: str):
        """Review 6 (mutants K01 to K03): Shift+Tab, Home/End and PgUp/PgDn
        pass a settling dialog, as the arrows and Tab do, and no test
        dropped them. Each moves what it moves (the focus, a text area's
        cursor, the text) while the dialog settles."""
        # Settling throughout: nothing here waits that long.
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 5)
        area = TextArea(text="hello world")
        sent = {"shift-tab": SHIFT_TAB, "home": "\x1b[H", "end": "\x1b[F", "pageup": PGUP, "pagedown": PGDN}[key]
        where: Callable[[], Any]
        if key == "shift-tab":  # from Yes to No
            dialog = Dialog("Approve", "Run it?", [ButtonConfig("Yes", result=True), ButtonConfig("No", result=False)])
            where = lambda: session.app.layout.current_window  # noqa: E731
        elif key in ("home", "end"):  # the text area has the focus
            dialog = Dialog("Note", area, [ButtonConfig("OK", result="ok")])
            where = lambda: area.buffer.cursor_position  # noqa: E731
        else:  # a box's text that doesn't fit
            text = "\n".join(f"line {i:02}" for i in range(40))
            dialog = Dialog("Long", text, [ButtonConfig("OK", result="ok")], max_height=12)
            where = lambda: first_line_shown(session)  # noqa: E731
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                if key == "home":
                    area.buffer.cursor_position = len(area.text)
                elif key == "pageup":
                    inp.send_text(DOWN * 5)  # ↓ scrolls a box's text
                    await wait_until(lambda: first_line_shown(session) == 5)
                before = where()
                mark = counter.count
                inp.send_text(sent)
                await counter.reaches(mark + 1)
                await wait_until(lambda: where() != before)
                assert opening.state is scopes_module.State.ENTERED  # read while it settled
                dialog.cancel()
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("how", ["ctrl-c", "sigint"])
    async def test_ctrl_c_while_it_settles_is_dropped_and_restarts_the_quiet_time(
        self, placement: str, how: str
    ):
        """Ctrl+C at a dialog is judged as Escape is: read while the dialog
        settles, it's dropped (the query goes on, the dialog stays open),
        and the quiet time starts again from it. Review 6 (mutant K04):
        Ctrl+C read while the session prints comes as SIGINT (the terminal
        in cooked mode), judged as Ctrl+C. (A settling dialog let both
        through, and they cancelled the query.) The Ctrl+C comes 0.2 s
        after the draw: available 0.3 s after the draw, the dialog would
        have been so 0.1 s after it."""
        answers: list[Any] = []
        ended: list[str] = []
        read_at: list[float] = []

        async def handler(text: str) -> None:
            try:
                answers.append(await session.yes_no_dialog(
                    "Approve", "Run: rm -rf build/ ?", placement=placement
                ))
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("clean up" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = session._dialogs._opening
                assert opening is not None
                await asyncio.sleep(self.SETTLE * 2 / 3)
                assert opening.state is scopes_module.State.ENTERED
                mark = counter.count
                # When the key is read: the quiet time starts again then.
                session.app.key_processor.after_key_press += lambda _: read_at.append(time.monotonic())
                press_ctrl_c(session, inp, how)
                await counter.reaches(mark + 1)
                assert opening.state is scopes_module.State.ENTERED
                assert dialog_open(session) and answers == [] and ended == []
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                assert opening.available_at - read_at[0] > self.SETTLE * 2 / 3
                inp.send_text(ENTER)
                await wait_until(lambda: answers == [True])
                assert ended == []

            await run_with(session, handler, script)

    async def test_an_escape_waiting_for_an_alt_keys_rest_as_it_opens_doesnt_cancel_it(self):
        """Review 6 (esc_before_open.py): an Escape pressed at the prompt,
        which the terminal has let go of (0.5 s), waits in the key
        processor for an Alt key's rest (the app's timeoutlen, 1 s). A
        dialog that opened meanwhile took it, unseen, when that wait ended:
        the key gate had let it through at the prompt. The open drops it,
        and the gate forgets what it decided."""
        with piped_session() as (session, inp):
            async with session:
                processor = session.app.key_processor
                inp.send_text(ESCAPE)  # at the prompt
                await wait_until(lambda: [press.key for press in processor.key_buffer] == [Keys.Escape])
                shown = asyncio.ensure_future(session.yes_no_dialog("Approve", "Run it?"))
                await asyncio.sleep(1.5)  # past the wait for an Alt key's rest
                inp.send_text(ENTER)
                assert await asyncio.wait_for(shown, timeout=2) is True


class TestTheReadmesHeadlessRecipe:
    """README, Dialogs: a headless test that types at a dialog waits for
    its first draw, then 0.5 s, before a key that answers it; before an
    Escape, 0.6 s after the key that ends a field edit. Followed as written,
    with the real 0.4 s. (Review 6 finding 6: "waits for it to be drawn,
    then 0.4 s" named no way to see the draw, and a sleep of 0.40 s after
    the call answered 0 of 5.)"""

    @pytest.fixture(autouse=True)
    def _real_quiet_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 0.4)

    @staticmethod
    def _watchdog() -> asyncio.TimerHandle:
        """Cancels this test's task should the recipe hang (it awaits with no timeout)."""
        task = asyncio.current_task()
        assert task is not None
        return asyncio.get_running_loop().call_later(5, task.cancel)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_it_answers_the_dialog(self, placement: str):
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Deploy", "Deploy to production?"))

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = ThinkingPromptSession(dialog_placement=placement)

            async def script(run: asyncio.Task[None]) -> None:
                watchdog = self._watchdog()
                # The README's recipe, as written:
                drawn = asyncio.Event()

                def on_render(app):  # type: ignore[no-untyped-def]
                    if not app.layout.has_focus(DEFAULT_BUFFER):  # a dialog has the keys
                        drawn.set()

                session.app.after_render += on_render
                pipe.send_text("deploy\r")  # your handler asks with a dialog
                await drawn.wait()
                await asyncio.sleep(0.5)
                pipe.send_text("\r")  # presses its focused button
                # (end of the recipe)
                await wait_until(lambda: answers == [True])
                watchdog.cancel()

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_it_answers_the_dialog_with_a_handler_that_removes_itself(self, placement: str):
        """Review 7 finding 8: an app's after_render handler that removes
        itself (one-shot, so a second dialog can get one of its own) made
        prompt_toolkit skip the next handler for that draw, the dialog's:
        the dialog wasn't counted as drawn, and the Enter was dropped."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Deploy", "Deploy to production?"))

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = ThinkingPromptSession(dialog_placement=placement)

            async def script(run: asyncio.Task[None]) -> None:
                watchdog = self._watchdog()
                drawn = asyncio.Event()

                def on_render(app):  # type: ignore[no-untyped-def]
                    if not app.layout.has_focus(DEFAULT_BUFFER):  # a dialog has the keys
                        drawn.set()
                        app.after_render -= on_render  # one-shot

                session.app.after_render += on_render
                pipe.send_text("deploy\r")  # your handler asks with a dialog
                await drawn.wait()
                await asyncio.sleep(0.5)
                pipe.send_text("\r")  # presses its focused button
                await wait_until(lambda: answers == [True], timeout=1)
                watchdog.cancel()

            await run_with(session, handler, script)

    async def test_an_escape_after_a_field_edit_waits_again(self):
        results: list[Any] = []
        dialog = Dialog("Deploy", fields=[TextField("tag", "Tag", default="v1")],
                        buttons=[ButtonConfig("OK", result="ok")])

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = ThinkingPromptSession()

            async def script(run: asyncio.Task[None]) -> None:
                watchdog = self._watchdog()
                drawn = asyncio.Event()

                def on_render(app):  # type: ignore[no-untyped-def]
                    if not app.layout.has_focus(DEFAULT_BUFFER):  # a dialog has the keys
                        drawn.set()

                session.app.after_render += on_render
                pipe.send_text("deploy\r")  # your handler asks with a dialog
                await drawn.wait()
                await asyncio.sleep(0.5)
                pipe.send_text("\r" + "2" + "\r")  # edit the tag, type, keep it
                await asyncio.sleep(0.6)  # after the key that ends a field edit, 0.6 s
                pipe.send_text("\x1b")
                await wait_until(lambda: results == [None])
                assert dialog.values == {"tag": "v12"}
                watchdog.cancel()

            await run_with(session, handler, script)

    async def test_an_escape_after_an_edit_an_escape_ended_waits_again(self):
        """W2 review: an Escape ends an edit once the wait for the rest of
        an Alt key is over, ~0.11 s after it's sent, and the 0.4 s count
        from then: 0.5 s after it left ~0.04 s (0.45 s: the second Escape
        was dropped)."""
        results: list[Any] = []
        dialog = Dialog("Deploy", fields=[TextField("tag", "Tag", default="v1")],
                        buttons=[ButtonConfig("OK", result="ok")])

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            session = ThinkingPromptSession()

            async def script(run: asyncio.Task[None]) -> None:
                watchdog = self._watchdog()
                drawn = asyncio.Event()

                def on_render(app):  # type: ignore[no-untyped-def]
                    if not app.layout.has_focus(DEFAULT_BUFFER):  # a dialog has the keys
                        drawn.set()

                session.app.after_render += on_render
                pipe.send_text("deploy\r")  # your handler asks with a dialog
                await drawn.wait()
                await asyncio.sleep(0.5)
                pipe.send_text("\r" + "2" + "\x1b")  # edit the tag, type, drop the edit
                await asyncio.sleep(0.6)  # after the key that ends a field edit, 0.6 s
                pipe.send_text("\x1b")
                await wait_until(lambda: results == [None])
                assert dialog.values == {"tag": "v1"}
                watchdog.cancel()

            await run_with(session, handler, script)


class TestDialogEscape:
    """Escape closes a dialog with its escape_result (None by default) —
    dialogs built with arguments included — unless the dialog sets escapable=False."""

    @staticmethod
    def _dialog(**kwargs: Any) -> Dialog:
        return Dialog("Pick", "Choose", [ButtonConfig("OK", result="ok")], **kwargs)

    async def test_escape_closes_dialog_with_none_by_default(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_not_escapable_dialog_ignores_escape(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog(escapable=False)))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await asyncio.sleep(1.0)  # past prompt_toolkit's Escape timeout
                assert results == [] and dialog_open(session)
                inp.send_text(ENTER)  # the focused OK button
                await wait_until(lambda: results == ["ok"])

            await run_with(session, handler, script)

    async def test_escape_ends_a_text_edit_at_once(self):
        """prompt_toolkit waited 1 s for an Alt key after Escape, on top of
        the 0.5 s it takes to tell Escape from an escape sequence: an edit
        ended 1.5 s after Escape, and a second Escape meanwhile dropped it
        and closed the dialog, the whole form with it. At a dialog both
        waits are 0.05 s: the edit ends in about 0.1 s."""
        dialog = Dialog("Login", fields=[TextField("user", "Username")])

        async def handler(text: str) -> None:
            await session.show_dialog(dialog)

        with piped_session() as (session, inp):
            usual = session.app.timeoutlen

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER + "bob")
                await wait_until(lambda: dialog._is_editing())
                started = time.monotonic()
                inp.send_text(ESCAPE)
                # The edit ends once both 0.05 s waits are over (a second
                # Escape within the quiet time of that end would be dropped;
                # the suite's quiet time is 0).
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: not dialog._is_editing() and not opening.editing, timeout=2)
                assert time.monotonic() - started < 0.4
                assert dialog_open(session)
                inp.send_text(ESCAPE)
                await wait_until(lambda: not dialog_open(session))
                assert session.app.timeoutlen == usual  # the prompt's Alt keys as before

            await run_with(session, handler, script)

    async def test_a_two_key_binding_works_while_a_dialog_is_open(self):
        """O8 / E4: the dialog's 50 ms wait for an Alt key's rest cut Ctrl+X Ctrl+K short."""
        fired: list[int] = []

        async def handler(text: str) -> None:
            pass

        with piped_session() as (session, inp):
            session.app.key_bindings.add("c-x", "c-k")(lambda event: fired.append(1))
            shown: asyncio.Future[Any] | None = None

            async def script(run: asyncio.Task[None]) -> None:
                nonlocal shown
                shown = asyncio.ensure_future(session.message_dialog("Note", "Hi"))
                try:
                    await wait_until(lambda: dialog_rendered(session))
                    inp.send_text("\x18")
                    await asyncio.sleep(0.15)
                    inp.send_text("\x0b")
                    await wait_until(lambda: fired == [1])
                    assert dialog_open(session)
                finally:
                    inp.send_text(ESCAPE)
                    await asyncio.wait_for(shown, timeout=3)

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize(
        "keys", ["\x1b[1;3C", "\x1b[1;3D", "\x1b[1;3H"], ids=["alt-right", "alt-left", "alt-home"]
    )
    async def test_an_alt_arrow_doesnt_close_it(self, placement: str, keys: str):
        """xterm sends Alt+arrow as one sequence, read as Escape and the
        arrow: an Alt key, not Escape. It closed the dialog."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog(placement=placement)))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(keys)
                await asyncio.sleep(0.3)
                assert results == [] and dialog_open(session)
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["ok"])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("keys", ["\x1bf", "\x1bx"], ids=["option-right", "alt-x"])
    async def test_escape_and_a_letter_close_it(self, keys: str):
        """Escape and a letter read together may be Alt+letter (Option+Right
        is Escape f in Terminal.app) or Escape with typing right after it:
        the dialog closes, the safe answer."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(keys)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_escape_then_typing_answers_no(self):
        """The terminal holds a lone Escape for 0.5 s: typing in that time
        comes with it. Read as an Alt key and ignored, the dialog stayed
        open, and the typing's space pressed Yes."""
        answers: list[Any] = []

        async def handler(text: str) -> None:
            answers.append(await session.yes_no_dialog("Approve", "Run: rm -rf build/ ?"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await asyncio.sleep(0.15)
                inp.send_text("no way")
                await wait_until(lambda: answers == [False])

            await run_with(session, handler, script)

    async def test_escape_twice_closes_it(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE + ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def _escape_in_an_edit_then(
        self, placement: str, quiet_time: float, keys: list[tuple[float, str]], first: str = ESCAPE
    ) -> bool:
        """A form whose name is being edited ("ann" to "annzzz"): Escape
        (``first``: the Escapes written together) drops the edit, then each
        of ``keys`` comes its seconds after the one before. Whether the form was still open after them (then
        closed with Escape after a pause)."""
        results: list[Any] = []
        kept: list[bool] = []
        dialog = Dialog(
            "Settings",
            fields=[TextField("n", "Name", default="ann"), TextField("c", "City", default="x")],
            buttons=[ButtonConfig("OK", result="ok")],
            placement=placement,
        )

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                await asyncio.sleep(quiet_time * 1.5)  # the user reads it
                inp.send_text(ENTER)  # edit the name
                await wait_until(lambda: dialog._is_editing())
                inp.send_text("zzz")
                await asyncio.sleep(0.5)  # the user reads what they typed
                mark = counter.count
                inp.send_text(first)  # drop the edit
                for gap, key in keys:
                    await asyncio.sleep(gap)
                    inp.send_text(key)
                await counter.reaches(mark + len(first) + len(keys), timeout=3)
                # Read, an Escape waits for an Alt key's rest before its binding runs.
                await wait_until(lambda: not session.app.key_processor.key_buffer)
                assert not dialog._is_editing()
                assert dialog.values["n"] == "ann"
                # Answered, it's closed at once (its slot is freed a turn later).
                kept.append(opening.is_open)
                if kept[0]:
                    await asyncio.sleep(quiet_time * 1.5)
                    inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)
        return kept[0]

    @pytest.mark.parametrize(("placement", "gap", "quiet"), [
        ("box", 0.15, 0.3), ("box", 0.25, 0.3), ("inline", 0.15, 0.3), ("inline", 0.25, 0.3),
        ("box", 0.35, 0.4),
    ])
    async def test_a_second_escape_soon_after_the_first_keeps_the_form(
        self, monkeypatch: pytest.MonkeyPatch, placement: str, gap: float, quiet: float
    ):
        """R5-5 (p06): an Escape pressed before the first one visibly ended
        the edit discarded the form. The first ends the edit about 0.1 s
        after it's pressed (the terminal holds it 0.05 s at a dialog, then
        prompt_toolkit waits 0.05 s for an Alt key's rest); a second one
        within the quiet time after that is dropped. (0.35 s with the real
        quiet time, 0.4 s.)"""
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", quiet)
        assert await self._escape_in_an_edit_then(placement, quiet, [(gap, ESCAPE)])

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_two_escapes_read_together_in_an_edit_end_it_and_keep_the_form(
        self, quiet_time: float, placement: str
    ):
        """Review 7 finding 14 (mutant G04): two Escapes in one write at an
        edit. The first ends the edit; the second is read before any draw
        shows the edit gone, finds it ended, and is dropped: the edit's
        typing is dropped, the form stays open. (Before, only a unit assert
        caught the second one closing the form.)"""
        assert await self._escape_in_an_edit_then(placement, quiet_time, [], first=ESCAPE * 2)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_second_escape_after_a_pause_closes_the_form(self, quiet_time: float, placement: str):
        """Guard: the second Escape is dropped only soon after the edit
        ends. Pressed 0.8 s after the first, when the user has seen the
        edit gone, it closes the form."""
        assert not await self._escape_in_an_edit_then(placement, quiet_time, [(0.8, ESCAPE)])

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_escape_down_escape_soon_after_an_edit_keeps_the_form(self, monkeypatch, placement: str):
        """Guard: the wait for a second Escape is fixed from the edit's end:
        a moving key between the two doesn't end it. (The real quiet time,
        0.4 s: the Down comes 0.1 s after the edit ends, the second Escape
        0.15 s before the wait does.)"""
        monkeypatch.setattr(scopes_module, "_SETTLE_SECONDS", 0.4)
        assert await self._escape_in_an_edit_then(placement, 0.4, [(0.2, DOWN), (0.1, ESCAPE)])

    async def test_an_enter_soon_after_an_edit_ends_edits_again(self, quiet_time: float):
        """An edit kept with Enter, then Enter again at once (one too many):
        after an edit ends only the keys that close the dialog wait; the
        Enter edits the field again, from the value kept. It answers
        nothing."""
        results: list[Any] = []
        dialog = Dialog(
            "Settings",
            fields=[TextField("n", "Name"), TextField("c", "City", default="x")],
            buttons=[ButtonConfig("OK", result="ok")],
        )

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(quiet_time * 1.5)  # the user reads it
                inp.send_text(ENTER)  # edit the name
                await wait_until(lambda: dialog._is_editing())
                inp.send_text("bob" + ENTER)  # keeps it
                await wait_until(lambda: not dialog._is_editing())
                mark = counter.count
                inp.send_text(ENTER)  # at once
                await counter.reaches(mark + 1)
                assert dialog._is_editing()
                assert dialog.values["n"] == "bob"
                assert dialog_open(session)
                assert results == []

            await run_with(session, handler, script)

    async def test_an_enter_read_with_the_escape_that_ends_an_edit_edits_again(
        self, quiet_time: float
    ):
        """Typed while the terminal holds the Escape, an Enter comes with
        it, and the two are read at once: the Escape ends the edit (its
        typing dropped), then the Enter is decided, before any draw shows
        the edit gone. After an edit ends only the keys that close the
        dialog wait: the Enter edits the field again, from the value
        before."""
        results: list[Any] = []
        dialog = Dialog(
            "Settings",
            fields=[TextField("n", "Name", default="ann"), TextField("c", "City", default="x")],
            buttons=[ButtonConfig("OK", result="ok")],
        )

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(quiet_time * 1.5)  # the user reads it
                inp.send_text(ENTER)  # edit the name
                await wait_until(lambda: dialog._is_editing())
                inp.send_text("zzz")
                await asyncio.sleep(0.5)  # the user reads what they typed
                mark = counter.count
                inp.send_text(ESCAPE + ENTER)
                await counter.reaches(mark + 2)
                await wait_until(lambda: not session.app.key_processor.key_buffer)
                assert dialog._is_editing()
                assert dialog.values["n"] == "ann"
                assert dialog_open(session)
                assert results == []

            await run_with(session, handler, script)

    async def test_a_key_a_pause_after_an_escape_ends_an_edit_is_taken(self, quiet_time: float):
        """Guard: the wait for a second Escape counts from the edit's end
        (which the draw that shows the edit gone notices), not from the
        next key (which it would drop, however long after)."""
        results: list[Any] = []
        dialog = Dialog(
            "Settings",
            fields=[TextField("n", "Name", default="ann"), TextField("c", "City", default="x")],
            buttons=[ButtonConfig("OK", result="ok")],
        )

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(quiet_time * 1.5)  # the user reads it
                inp.send_text(ENTER)  # edit the name
                await wait_until(lambda: dialog._is_editing())
                inp.send_text("zzz" + ESCAPE)
                await wait_until(lambda: not dialog._is_editing())
                await asyncio.sleep(quiet_time * 1.5)  # the user sees the edit gone
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_the_terminal_lets_a_lone_escape_go_at_once_while_a_dialog_is_open(self):
        """The terminal holds a lone Escape (it may start a sequence) for
        the app's ttimeoutlen, 0.5 s; a dialog's settling didn't see it
        meanwhile. While a dialog is open the hold is 0.05 s, and once it
        closes, the app's own again."""
        with piped_session() as (session, inp):
            usual = session.app.ttimeoutlen

            async def script(run: asyncio.Task[None]) -> None:
                loop = asyncio.get_running_loop()
                shown = asyncio.ensure_future(session.yes_no_dialog("Approve", "Sure?"))
                await wait_until(lambda: dialog_rendered(session))
                sent = loop.time()
                inp.send_text(ESCAPE)
                assert await asyncio.wait_for(shown, timeout=2) is False
                assert loop.time() - sent < 0.3
                assert session.app.ttimeoutlen == usual

            await run_with(session, lambda text: None, script)

    async def test_timeouts_a_button_handler_sets_stay_after_the_show(self):
        """Review 7 finding 10: a show put the app's own timeoutlen and
        ttimeoutlen back as it ended, over the ones the app had set
        meanwhile (here, a button's handler). It puts back only a value
        that's still the dialog's."""
        dialog = Dialog("Approve", "Run it?")

        def handler() -> None:
            session.app.ttimeoutlen, session.app.timeoutlen = 0.25, 2.0
            dialog.set_result("set")

        dialog.buttons = [ButtonConfig("Yes", handler=handler)]
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                assert await asyncio.wait_for(shown, timeout=2) == "set"
                assert (session.app.ttimeoutlen, session.app.timeoutlen) == (0.25, 2.0)

            await run_with(session, lambda text: None, script)

    async def test_timeouts_are_untouched_when_the_dialog_fails_to_build(self):
        """Review 7 finding 14 (mutant T06): a dialog whose build_body raises
        was never opened: the app's timeouts stay as they were. (Put back
        from values never saved, they changed, here to the manager's
        starting ones.)"""

        class Broken(Dialog):
            def build_body(self):
                raise RuntimeError("bug in build_body")

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                # The values the manager starts with, and the dialog's own.
                session.app.timeoutlen = 0.0
                session.app.ttimeoutlen = 0.05
                with pytest.raises(RuntimeError, match="bug in build_body"):
                    await asyncio.wait_for(session.show_dialog(Broken(buttons=[ButtonConfig("OK")])), 2)
                assert (session.app.timeoutlen, session.app.ttimeoutlen) == (0.0, 0.05)

            await run_with(session, lambda text: None, script)

    async def test_timeouts_are_put_back_when_the_dialog_has_nothing_to_focus(self):
        """The same show fails after the timeouts are set (nothing takes
        the focus): the app's own come back."""
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                session.app.timeoutlen, session.app.ttimeoutlen = 0.7, 1.5
                with pytest.raises(ValueError, match="has nothing to focus"):
                    await asyncio.wait_for(session.show_dialog(Dialog("Nothing", "No button")), 2)
                assert (session.app.timeoutlen, session.app.ttimeoutlen) == (0.7, 1.5)

            await run_with(session, lambda text: None, script)

    async def test_a_timeoutlen_the_app_sets_during_a_show_is_its_own(self):
        """A timeoutlen the app sets while a dialog is open is the one the
        dialog uses after keys other than Escape, and it stays once the
        show ends (after a key, the dialog put back the one from before
        the show)."""
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.yes_no_dialog("Approve", "Sure?"))
                await wait_until(lambda: dialog_rendered(session))
                session.app.timeoutlen = 2.0
                counter = KeyCounter(session)
                inp.send_text(TAB)  # to No
                await counter.reaches(1)
                assert session.app.timeoutlen == 2.0
                inp.send_text(ENTER)
                assert await asyncio.wait_for(shown, timeout=2) is False
                assert session.app.timeoutlen == 2.0

            await run_with(session, lambda text: None, script)

    async def test_an_input_whose_flush_keys_cant_be_set_runs_the_session(self):
        """Review 6 finding 5: the key gate replaced the input's flush_keys
        for the block. An input whose flush_keys can't be set (a wrapper's
        read-only property) failed the block's entry with the app left
        running, and the next `async with` raised "already running". The
        session leaves the input alone: both blocks run, with a dialog."""
        from prompt_toolkit.input import Input

        class Wrapped(Input):
            def __init__(self, inner: PipeInput) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

            @property
            def flush_keys(self) -> Any:  # type: ignore[override]
                return self._inner.flush_keys

            @property
            def closed(self) -> bool:
                return self._inner.closed

            def fileno(self) -> int:
                return self._inner.fileno()

            def typeahead_hash(self) -> str:
                return self._inner.typeahead_hash()

            def read_keys(self) -> Any:
                return self._inner.read_keys()

            def raw_mode(self) -> Any:
                return self._inner.raw_mode()

            def cooked_mode(self) -> Any:
                return self._inner.cooked_mode()

            def attach(self, callback: Callable[[], None]) -> Any:
                return self._inner.attach(callback)

            def detach(self) -> Any:
                return self._inner.detach()

            def close(self) -> None:
                self._inner.close()

        with create_pipe_input() as pipe, create_app_session(input=Wrapped(pipe), output=DummyOutput()):
            session = ThinkingPromptSession()
            for _ in range(2):
                async with session:
                    shown = asyncio.ensure_future(session.yes_no_dialog("Approve", "Sure?"))
                    await wait_until(lambda: dialog_rendered(session))
                    pipe.send_text(ENTER)
                    assert await asyncio.wait_for(shown, timeout=2) is True
                assert not session.app.is_running


class TestCtrlCAtADialog:
    """Ctrl+C at an open dialog closes it as Escape does, with its
    escape_result, an escapable=False one too; the handler or query that
    awaits it goes on, and a second Ctrl+C, at the prompt, cancels it.
    (It cancelled the query, and a dialog a background task showed stayed
    open.) While a dialog settles it's dropped: TestKeysTypedAsADialogOpens."""

    @staticmethod
    def _dialog(**kwargs: Any) -> Dialog:
        return Dialog(
            "Deploy", "Deploy to production?", [ButtonConfig("Deploy", result="deploy")],
            escape_result="kept", **kwargs,
        )

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("escapable", [True, False], ids=["escapable", "ignores-escape"])
    @pytest.mark.parametrize("how", ["ctrl-c", "sigint"])
    async def test_it_closes_the_dialog_and_the_handler_goes_on(
        self, placement: str, escapable: bool, how: str
    ):
        got: list[Any] = []
        ended: list[str] = []
        go_on = asyncio.Event()
        dialog = self._dialog(escapable=escapable, placement=placement)

        async def handler(text: str) -> None:
            try:
                got.append(await session.show_dialog(dialog))
                await go_on.wait()  # the handler's work after the dialog
                ended.append("done")
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                press_ctrl_c(session, inp, how)
                await wait_until(lambda: got == ["kept"])
                await wait_until(lambda: not dialog_open(session))
                assert ended == [] and session._query_running()
                go_on.set()
                await wait_until(lambda: ended == ["done"])
                await wait_until(lambda: waiting_for_input(session))

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_second_ctrl_c_at_the_prompt_cancels_the_handler(self, placement: str):
        got: list[Any] = []
        ended: list[str] = []

        async def handler(text: str) -> None:
            try:
                got.append(await session.show_dialog(self._dialog(placement=placement)))
                await asyncio.Event().wait()  # the handler's work after the dialog
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(CTRL_C)
                await wait_until(lambda: got == ["kept"] and not dialog_open(session))
                assert ended == []
                inp.send_text(CTRL_C)
                await wait_until(lambda: ended == ["cancelled"])
                await wait_until(lambda: waiting_for_input(session))
                assert not run.done()

            await run_with(session, handler, script)

    @pytest.mark.parametrize(("placement", "rows", "columns"), [("box", 24, 12), ("inline", 5, 70)])
    @pytest.mark.parametrize("how", ["ctrl-c", "sigint"])
    async def test_under_its_notice_it_closes_a_dialog_that_ignores_escape(
        self, placement: str, rows: int, columns: int, how: str
    ):
        """A dialog the terminal is too small for shows its notice (a box's
        "Terminal too small", inline prompt_toolkit's "Window too small"),
        which takes only Escape, if escapable, and Ctrl+C, whatever
        escapable is: a dialog that ignores Escape can still be left."""
        got: list[Any] = []
        dialog = self._dialog(escapable=False, placement=placement)

        async def handler(text: str) -> None:
            got.append(await session.show_dialog(dialog))

        with piped_session(rows=rows, columns=columns) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.notice_shown)
                assert not opening.ever_shown
                press_ctrl_c(session, inp, how)
                await wait_until(lambda: got == ["kept"])

            await run_with(session, handler, script)

    @pytest.mark.parametrize(("placement", "rows", "columns"), [("box", 24, 12), ("inline", 5, 70)])
    async def test_a_ctrl_c_read_with_an_escape_isnt_the_escapes_rest(
        self, placement: str, rows: int, columns: int
    ):
        """G6 drops the key read with a dropped Escape (an Alt key's rest).
        A Ctrl+C never is one: under the notice of a dialog that ignores
        Escape, the Escape is dropped, and the Ctrl+C read with it still
        closes the dialog."""
        got: list[Any] = []
        dialog = self._dialog(escapable=False, placement=placement)

        async def handler(text: str) -> None:
            got.append(await session.show_dialog(dialog))

        with piped_session(rows=rows, columns=columns) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.notice_shown)
                inp.send_text(ESCAPE + CTRL_C)  # one write: one read
                await wait_until(lambda: got == ["kept"])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("field", ["text", "dropdown"])
    @pytest.mark.parametrize("how", ["ctrl-c", "sigint"])
    async def test_in_a_field_edit_it_ends_the_edit_as_escape_does(
        self, quiet_time: float, placement: str, field: str, how: str
    ):
        """Ctrl+C in a field edit (a text field's, a dropdown's open menu)
        ends it, the value as before, and the dialog stays open; as SIGINT
        too (the field's binding, not the dialog's, which closes the form).
        A second Ctrl+C read within the quiet time after the edit ended is
        dropped: pressed before the user saw the first one end the edit, it
        would close the form. One after it closes the dialog."""
        got: list[Any] = []
        if field == "text":
            first: Field = TextField("first", "Name", default="ann")
            edit, keys = "zzz", 3
        else:
            first = DropdownField("first", "Model", options=["gpt-4o", "o1", "o3"], default="gpt-4o")
            edit, keys = DOWN, 1
        before = "ann" if field == "text" else "gpt-4o"
        dialog = Dialog(
            "Settings", fields=[first, TextField("city", "City", default="x")],
            buttons=[ButtonConfig("OK", result="ok")], escape_result="kept", placement=placement,
        )

        async def handler(text: str) -> None:
            got.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):
            counter = KeyCounter(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                inp.send_text(ENTER)  # edit the first field
                await wait_until(dialog._is_editing)
                mark = counter.count
                inp.send_text(edit)
                await counter.reaches(mark + keys)
                press_ctrl_c(session, inp, how)
                await counter.reaches(mark + keys + 1)
                assert not dialog._is_editing()
                assert dialog.values["first"] == before
                assert opening.is_open
                press_ctrl_c(session, inp, how)  # at once
                await counter.reaches(mark + keys + 2)
                assert opening.is_open and got == []
                await asyncio.sleep(quiet_time * 1.5)  # the user sees the edit gone
                press_ctrl_c(session, inp, how)
                await wait_until(lambda: got == ["kept"])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_it_closes_a_dialog_a_background_task_shows_and_keeps_the_draft(self, placement: str):
        """README, Dialogs: a dialog a background task shows closes too,
        with its escape_result, and the task goes on. The draft typed at
        the prompt under it stays, nothing is said, and the app keeps
        running. (Ctrl+C left such a dialog open.)"""
        got: list[Any] = []
        errors: list[BaseException] = []

        async def ask() -> None:
            try:
                got.append(await session.show_dialog(self._dialog(placement=placement)))
            except BaseException as exc:  # noqa: BLE001 - what the task ended with
                errors.append(exc)

        with piped_session(status_text="READY") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("draft")
                await wait_until(lambda: session._default_buffer.text == "draft")
                task = asyncio.create_task(ask())
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(CTRL_C)
                await wait_until(lambda: got == ["kept"] and task.done())
                await wait_until(lambda: not dialog_open(session))
                assert errors == []
                assert session._default_buffer.text == "draft"
                assert session._status_now() == "READY"
                assert not run.done() and waiting_for_input(session)

            await run_with(session, lambda text: None, script)


class TestDialogsEndToEnd:
    """Dialogs driven with real keys on a running session."""

    async def test_buttonless_dialog_with_focusable_body_closes_with_escape(self):
        """No buttons is fine when the body can take focus: typing goes into
        the body (not the hidden prompt), and Escape closes the dialog."""
        from prompt_toolkit.widgets import TextArea

        results: list[Any] = []
        field = TextArea(multiline=False)

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(Dialog("Note", field)))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("hi")
                await wait_until(lambda: field.text == "hi")
                assert session._default_buffer.text == ""
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_login_style_dialog_stays_open_until_input_is_valid(self):
        from prompt_toolkit.layout import HSplit
        from prompt_toolkit.widgets import Label, TextArea

        results: list[Any] = []

        async def handler(text: str) -> None:
            user = TextArea(multiline=False)

            def login() -> None:
                if user.text:
                    dlg.set_result(user.text)

            dlg = Dialog(
                "Login",
                HSplit([Label("User:"), user]),
                [ButtonConfig("Login", handler=login), ButtonConfig("Cancel")],
            )
            results.append(await session.show_dialog(dlg))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + ENTER)  # Login with the field still empty
                await asyncio.sleep(0.2)
                assert results == [] and dialog_open(session)
                inp.send_text(SHIFT_TAB + "alice" + TAB + ENTER)
                await wait_until(lambda: results == ["alice"])

            await run_with(session, handler, script)

    async def test_subclassed_login_dialog_types_into_its_field(self):
        """Pins the documented subclass pattern (README's LoginDialog): the
        cursor starts on the field, and Login keeps the dialog open while
        the field is empty."""

        class LoginDialog(Dialog):
            title = "Login"
            fields = [TextField("user", "Username")]

            def get_buttons(self):
                return [
                    ButtonConfig("Login", handler=self.login),
                    ButtonConfig("Cancel", handler=self.cancel),
                ]

            def login(self):
                if self.values["user"]:  # stays open while empty
                    self.set_result(self.values["user"])

        dialog = LoginDialog()
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + ENTER)                  # Login with the field still empty
                inp.send_text(SHIFT_TAB + ENTER + "alice")  # back to the field: edit it
                await wait_until(lambda: on_screen(session, "alice"))
                assert results == [] and dialog_open(session)
                inp.send_text(ENTER)                        # keep the edit
                await wait_until(lambda: not dialog._is_editing())
                inp.send_text(TAB + ENTER)                  # Login
                await wait_until(lambda: results == ["alice"])

            await run_with(session, handler, script)

    async def test_choice_dialog_returns_option_chosen_with_arrow_keys(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(
                await session.choice_dialog("Theme", "Pick:", ["Light", "Dark", "System"])
            )

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + ENTER)  # "Dark": Enter presses OK
                await wait_until(lambda: results == ["Dark"])

            await run_with(session, handler, script)

    async def test_box_dropdown_starts_on_the_default(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.choice_dialog(
                "Theme", "Pick:", ["Light", "Dark", "System"], default="Dark"
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "❯ Dark"), screen_lines(session)
                inp.send_text(DOWN + ENTER)  # the one after "Dark"; Enter presses OK
                await wait_until(lambda: results == ["System"])

            await run_with(session, handler, script)

    async def test_keys_pressed_before_first_render_are_dropped(self):
        """Keys pressed in the instant between a dialog opening and its first
        render (typed ahead) are dropped: nobody has seen it. Its Tab
        navigation works once it's drawn. A delayed redraw makes the window
        deterministic."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(
                await session.choice_dialog("Theme", "Pick:", ["Light", "Dark", "System"])
            )

        with piped_session() as (session, inp):
            session.app.min_redraw_interval = 0.5  # render lags behind input

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                inp.send_text(DOWN + " ")  # "Dark", before the dialog's first render
                await wait_until(lambda: dialog_rendered(session), timeout=3)
                inp.send_text(TAB + ENTER)  # OK
                await wait_until(lambda: results == ["Light"], timeout=3)

            await run_with(session, handler, script)

    async def test_escape_on_yes_no_dialog_returns_false(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.yes_no_dialog("Question", "Sure?"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [False])

            await run_with(session, handler, script)


class TestDialogsAtTheBottomOfTheTerminal:
    """With the prompt on the terminal's last rows, the app gets only the rows
    its layout asks for. A dialog shows whole on the frame it opens, without
    a key press to redraw it."""

    OPTIONS = ["Light", "Dark", "System", "High Contrast"]

    def _shows(self, frame: list[str], *texts: str) -> bool:
        return all(any(text in line for line in frame) for text in texts)

    async def test_a_box_dialog_opens_whole(self):
        frame = await first_dialog_frame(
            lambda s: s.choice_dialog("Select Theme", "Pick:", self.OPTIONS, default="System"),
            rows=24, below_cursor=4,
        )
        assert self._shows(frame, "Select Theme", *self.OPTIONS, "OK", "Cancel"), frame

    async def test_a_box_dialog_with_a_max_height_keeps_its_title(self):
        body = "\n".join(f"line {i}" for i in range(30))
        frame = await first_dialog_frame(
            lambda s: s.show_dialog(Dialog("Select Theme", body, [ButtonConfig("OK")], max_height=12)),
            rows=24, below_cursor=4,
        )
        assert self._shows(frame, "Select Theme", "line 0", "OK"), frame

    async def test_a_box_dialog_taller_than_the_terminal_keeps_the_layout(self):
        options = [f"Option {i}" for i in range(40)]
        frame = await first_dialog_frame(
            lambda s: s.choice_dialog("Select Theme", "Pick:", options), rows=24, below_cursor=4
        )
        assert self._shows(frame, "Select Theme", ">>>", "Ctrl+C: cancel"), frame
        assert not self._shows(frame, "Window too small"), frame

    async def test_an_inline_dialog_opens_whole(self):
        frame = await first_dialog_frame(
            lambda s: s.choice_dialog(
                "Select Theme", "Pick:", self.OPTIONS, default="System", placement="inline"
            ),
            rows=24, below_cursor=4,
        )
        assert self._shows(frame, "Select Theme", *self.OPTIONS), frame


class TestBoxOverItsRoom:
    """The box sits over the rows the session reserved for it, between the
    prompt and the status bar, where an inline dialog would be; not
    centered over the whole drawn area (which covered the status bar, or
    the prompt)."""

    @staticmethod
    def _rows(session: ThinkingPromptSession) -> tuple[list[str], int, int]:
        frame = screen_lines(session)
        prompt, status = prompt_and_status_rows(session)
        return frame, prompt, status

    async def _open_at_top(self, make_dialog: Callable[[ThinkingPromptSession], Any], **terminal: Any) -> tuple[list[str], int, int]:
        """The frame with the dialog open, the prompt row and the status row."""
        closed: list[bool] = []
        seen: list[tuple[list[str], int, int]] = []

        async def handler(text: str) -> None:
            await make_dialog(session)
            closed.append(True)

        with piped_session(**terminal) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                # dialog_rendered needs a focused window; a notice has none.
                await wait_until(lambda: dialog_open(session) and any("┌" in line for line in screen_lines(session)))
                seen.append(self._rows(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: closed == [True])

            await run_with(session, handler, script)
        return seen[0]

    async def test_the_box_starts_on_the_rooms_first_row(self):
        frame, prompt, status = await self._open_at_top(
            lambda s: s.message_dialog("Hello", "Some text", placement="box"), rows=30
        )
        top = next(i for i, line in enumerate(frame) if "┌" in line)
        assert top == prompt + 2, frame  # the row after the prompt's separator
        assert max(i for i, line in enumerate(frame) if "┘" in line) < status
        assert "Ctrl+C: cancel" in frame[status], frame

    async def test_a_settings_form_leaves_the_status_bar_whole(self):
        items = [CheckboxField(key=f"s{i}", label=f"Setting {i}") for i in range(4)]
        frame, prompt, status = await self._open_at_top(
            lambda s: s.show_dialog(settings_form(items, placement="box")), rows=30
        )
        assert next(i for i, line in enumerate(frame) if "┌" in line) == prompt + 2, frame
        assert frame[status].startswith("Ctrl+C: cancel") and "│" not in frame[status], frame

    async def test_the_notice_takes_the_rooms_place_too(self):
        frame, prompt, status = await self._open_at_top(
            lambda s: s.yes_no_dialog("Delete files?", "This removes 3 files.", placement="box"),
            rows=30, columns=12,
        )
        top = next(i for i, line in enumerate(frame) if "┌" in line)
        assert top == prompt + 2, frame
        assert any("too small" in line for line in frame[top:status]), frame
        assert "Ctrl+C" in frame[status] and "│" not in frame[status], frame

    async def test_a_multi_line_prompt_keeps_its_lines(self):
        """Two lines more of prompt leave a tall form fewer rows than the
        terminal less 4: it takes the rows it gets, under the prompt."""
        items = [
            CheckboxField(key=f"s{i}", label=f"Setting {i}", description=f"About {i}") for i in range(11)
        ]
        frame, _, status = await self._open_at_top(
            lambda s: s.show_dialog(settings_form(items, placement="box")),
            rows=24, message="line one\nline two\n>>> ",
        )
        last_prompt_line = next(i for i, line in enumerate(frame) if line.startswith(">>>"))
        assert next(i for i, line in enumerate(frame) if "┌" in line) == last_prompt_line + 2, frame
        for text in ("line one", "line two", ">>>"):
            (line,) = [line for line in frame if text in line]
            assert "│" not in line and "┌" not in line, frame
        assert frame[status].startswith("Ctrl+C") and "│" not in frame[status], frame

class TestBoxInASqueezedRoom:
    """When the rest of the layout takes rows from the box's (a thinking
    box), the box takes the rows it got and scrolls the rest, as an inline
    dialog does. Only rows fewer than its smallest size center it, never
    flipped over the status bar nor squeezed into "Window too small"."""

    @staticmethod
    def _form() -> list[Any]:
        return [CheckboxField(key=f"s{i}", label=f"Setting {i}") for i in range(11)]

    async def _frame_with(
        self,
        make_dialog: Callable[[ThinkingPromptSession], Any],
        *,
        title: str,
        thought_lines: int = 0,
        **terminal: Any,
    ) -> tuple[list[str], int, int]:
        """The settled frame with the dialog (titled ``title``) drawn, the
        prompt row and the status row."""
        closed: list[bool] = []
        seen: list[tuple[list[str], int, int]] = []

        async def handler(text: str) -> None:
            if thought_lines:
                async with session.thinking() as ctx:
                    ctx.append("\n".join(f"thought {i}" for i in range(thought_lines)))
                    await make_dialog(session)
            else:
                await make_dialog(session)
            closed.append(True)

        with piped_session(**terminal) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session) and on_screen(session, title))
                await asyncio.sleep(0.3)
                seen.append((screen_lines(session), *prompt_and_status_rows(session)))
                inp.send_text(ESCAPE * 2)
                await wait_until(lambda: closed == [True])

            await run_with(session, handler, script)
        return seen[0]

    @pytest.mark.parametrize("rows", [24, 30])
    async def test_a_settings_form_shares_the_rows_with_a_thinking_box(self, rows):
        frame, prompt, status = await self._frame_with(
            lambda s: s.show_dialog(settings_form(self._form(), placement="box")),
            title="Settings", thought_lines=20, rows=rows,
        )
        top = next(i for i, line in enumerate(frame) if "┌" in line)
        bottom = max(i for i, line in enumerate(frame) if "┘" in line)
        assert top == prompt + 2 and bottom < status, frame
        assert frame[status].startswith("Ctrl+C"), frame
        # The thinking box keeps its newest lines in view above the prompt...
        assert any(line.startswith("thought 19") for line in frame[:prompt]), frame
        # ...and the form scrolls in the rows left to it.
        text = "\n".join(frame)
        assert "Setting 0" in text and "Setting 10" not in text, frame

    @pytest.mark.parametrize("rows", [5, 6])
    async def test_a_message_dialog_in_a_tiny_terminal_is_not_too_small(self, rows):
        frame, _, _ = await self._frame_with(
            lambda s: s.message_dialog("Hello", "Some text", placement="box"), title="Hello", rows=rows
        )
        assert on_frame(frame, "Some text"), frame
        assert not any("Window too sm" in line for line in frame), frame

    @pytest.mark.parametrize("rows", [7, 8, 9])
    async def test_the_status_bar_stays_whole_in_a_short_terminal(self, rows):
        frame, prompt, status = await self._frame_with(
            lambda s: s.show_dialog(settings_form(self._form()[:2], placement="box")),
            title="Settings", rows=rows,
        )
        assert on_frame(frame, "Setting 0"), frame
        assert frame[status].startswith("Ctrl+C") and "│" not in frame[status], frame


class TestBoxMaxHeight:
    """A box dialog is no taller than its max_height and the terminal (less
    the prompt's rows); its body scrolls within that."""

    TEXT = "\n".join(f"line {i:02}" for i in range(40))

    async def test_stays_within_its_max_height(self):
        frame = await first_dialog_frame(
            lambda s: s.message_dialog("Long", self.TEXT, max_height=12, placement="box"), rows=40
        )
        assert box_height(frame) == 12
        assert on_frame(frame, "line 00") and not on_frame(frame, "line 39")

    async def test_fits_the_terminal_by_default(self):
        frame = await first_dialog_frame(
            lambda s: s.message_dialog("Long", self.TEXT, placement="box"), rows=24
        )
        assert box_height(frame) == 24 - 4

    async def test_opens_in_a_tiny_terminal(self):
        frame = await first_dialog_frame(
            lambda s: s.message_dialog("Tiny", "hello", max_height=12, placement="box"), rows=8
        )
        assert on_frame(frame, "Tiny") and on_frame(frame, "hello")

    async def test_a_width_narrower_than_its_buttons_still_shows_them(self):
        frame = await first_dialog_frame(
            lambda s: s.show_dialog(Dialog(
                "Delete files?", "This removes 3 files.",
                [ButtonConfig("Delete", result=True), ButtonConfig("Cancel", result=False)],
                width=14, placement="box",
            )),
            rows=24,
        )
        assert on_frame(frame, "This removes") and on_frame(frame, "Delete") and on_frame(frame, "Cancel"), frame

    async def test_a_settings_form_follows_the_cursor_within_its_max_height(self):
        items = [CheckboxField(key=f"s{i}", label=f"Setting {i:02}") for i in range(20)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items, title="Many", max_height=12, placement="box")))

        with piped_session(rows=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert not on_screen(session, "Setting 19")
                inp.send_text(DOWN * 19)
                await wait_until(lambda: on_screen(session, "❯ Setting 19"))
                assert box_height(screen_lines(session)) == 12
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)


class TestBoxTextScrolling:
    """A box dialog's text body scrolls with PgUp/PgDn and ↑↓ when it
    doesn't fit; the focused button keeps the focus."""

    TEXT = "\n".join(f"line {i:02}" for i in range(40))

    async def _run(self, text: str, keys_script: Callable[[ThinkingPromptSession, PipeInput], Awaitable[None]]) -> None:
        closed: list[bool] = []

        async def handler(_: str) -> None:
            await session.message_dialog("Long", text, max_height=12, placement="box")
            closed.append(True)

        with piped_session(rows=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert first_line_shown(session) == 0
                await keys_script(session, inp)
                inp.send_text(ENTER)  # OK still has the focus
                await wait_until(lambda: closed == [True])

            await run_with(session, handler, script)

    async def test_pagedown_and_pageup_page_through_the_text(self):
        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            inp.send_text(PGDN)
            await wait_until(lambda: (first_line_shown(session) or 0) > 1)
            inp.send_text(PGUP)
            await wait_until(lambda: first_line_shown(session) == 0)

        await self._run(self.TEXT, keys)

    async def test_arrows_scroll_a_line(self):
        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            inp.send_text(DOWN)
            await wait_until(lambda: first_line_shown(session) == 1)
            inp.send_text(UP)
            await wait_until(lambda: first_line_shown(session) == 0)

        await self._run(self.TEXT, keys)

    async def test_scrolling_stops_at_the_end(self):
        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            inp.send_text(PGDN * 20)
            await wait_until(lambda: on_screen(session, "line 39"))
            first = first_line_shown(session)
            inp.send_text(DOWN + UP)  # ↓ stays at the end, so ↑ shows the line above it
            await wait_until(lambda: first_line_shown(session) == first - 1)

        await self._run(self.TEXT, keys)

    async def test_keys_do_nothing_when_the_text_fits(self):
        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            before = await settled_renders(session)
            inp.send_text(DOWN + PGDN + TAB)  # Tab keeps OK focused and redraws
            await wait_until(lambda: session.app.render_counter > before)
            assert first_line_shown(session) == 0

        await self._run("\n".join(f"line {i:02}" for i in range(3)), keys)


class TestBoxLongLists:
    """A box dialog's list taller than its cap scrolls with the cursor, and
    the text above the list shows whenever the cursor is at the top."""

    async def test_a_long_dropdown_shows_its_question_at_the_top(self):
        """A choice list's question scrolls with its options, like a check
        list's: it shows at the top and again back at the first option."""
        options = [f"option {i:02}" for i in range(30)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.choice_dialog(
                "Pick", "Which one?", options, placement="box"
            ))

        with piped_session(rows=24) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "Which one?"), screen_lines(session)
                assert not on_screen(session, "^^")  # one scrollbar
                inp.send_text(DOWN * 29)
                await wait_until(lambda: on_screen(session, "option 29"))
                assert not on_screen(session, "Which one?")  # scrolled off
                inp.send_text(UP * 29)
                await wait_until(lambda: on_screen(session, "❯ option 00"))
                assert on_screen(session, "Which one?"), screen_lines(session)
                inp.send_text(DOWN * 3 + ENTER)  # option 03; Enter presses OK
                await wait_until(lambda: results == ["option 03"])

            await run_with(session, handler, script)

    async def test_a_long_check_list_shows_its_text_again_back_at_the_top(self):
        options = [f"option {i:02}" for i in range(20)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.checklist_dialog(
                "Tools", "Pick any of these", options, max_height=12, placement="box"
            ))

        with piped_session(rows=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "Pick any of these")
                inp.send_text(DOWN * 19)
                await wait_until(lambda: on_screen(session, "❯ [ ] option 19"))
                assert not on_screen(session, "Pick any of these")  # scrolled off
                inp.send_text(UP * 19)
                await wait_until(lambda: on_screen(session, "❯ [ ] option 00"))
                assert on_screen(session, "Pick any of these"), screen_lines(session)
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)


class TestInlineMaxHeight:
    """An inline dialog fits its max_height (and its text body the
    terminal); its text scrolls with ↑↓ (and PgUp/PgDn)."""

    TEXT = "\n".join(f"line {i:02}" for i in range(40))

    async def _message(self, text: str, rows: int, script_body, **kwargs: Any) -> None:
        closed: list[bool] = []

        async def handler(_: str) -> None:
            await session.message_dialog("Long", text, placement="inline", **kwargs)
            closed.append(True)

        with piped_session(rows=rows) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await wait_until(lambda: cursor_row(session) == "❯ 1. OK")
                await script_body(session, inp)
                inp.send_text(ENTER)
                await wait_until(lambda: closed == [True])

            await run_with(session, handler, script)

    async def test_stays_within_its_max_height(self):
        async def check(session: ThinkingPromptSession, inp: PipeInput) -> None:
            assert inline_height(session) == 12

        await self._message(self.TEXT, 40, check, max_height=12)

    async def test_a_text_fits_the_terminal_by_default(self):
        async def check(session: ThinkingPromptSession, inp: PipeInput) -> None:
            assert inline_height(session) == 24 - 4
            assert first_line_shown(session) == 0

        await self._message(self.TEXT, 24, check)

    async def test_pagedown_and_pageup_page_through_the_text(self):
        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            await wait_until(lambda: on_screen(session, "↑↓ scroll"))
            inp.send_text(PGDN)
            await wait_until(lambda: (first_line_shown(session) or 0) > 1)
            inp.send_text(PGUP)
            await wait_until(lambda: first_line_shown(session) == 0)

        await self._message(self.TEXT, 24, keys)

    async def test_the_arrows_scroll_the_text_a_line_from_its_action(self):
        """No other stop to go to: ↓ and ↑ read the text above the action,
        which keeps the cursor."""

        async def keys(session: ThinkingPromptSession, inp: PipeInput) -> None:
            inp.send_text(DOWN)
            await wait_until(lambda: first_line_shown(session) == 1)
            inp.send_text(DOWN + DOWN)
            await wait_until(lambda: first_line_shown(session) == 3)
            inp.send_text(UP)
            await wait_until(lambda: first_line_shown(session) == 2)
            assert cursor_row(session) == "❯ 1. OK"

        await self._message(self.TEXT, 24, keys)

    async def test_a_short_terminal_takes_the_blank_rows_first(self):
        """In 8 rows, 4 for the dialog: its title, a text line, the action
        and the hint, which says the text scrolls; no blank row."""

        async def check(session: ThinkingPromptSession, inp: PipeInput) -> None:
            await settled_renders(session)
            prompt, status = prompt_and_status_rows(session)
            rows = screen_lines(session)[prompt + 2:status]
            assert rows[0] == "Long" and rows[1].startswith("line "), rows
            assert rows[-2] == "❯ 1. OK" and "↑↓ scroll" in rows[-1], rows
            assert "" not in rows, rows

        await self._message(self.TEXT, 8, check)

    async def test_the_hint_has_no_scroll_keys_when_the_text_fits(self):
        async def check(session: ThinkingPromptSession, inp: PipeInput) -> None:
            assert not on_screen(session, "PgUp/PgDn")

        await self._message("just a line", 24, check)

    async def test_a_settings_form_follows_the_cursor_within_its_max_height(self):
        items = [CheckboxField(key=f"s{i}", label=f"Setting {i:02}") for i in range(20)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items, title="Many", max_height=12, placement="inline")))

        with piped_session(rows=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 20)
                await wait_until(lambda: cursor_row(session) == "❯ 1. Save")
                assert inline_height(session) == 12
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)


class TestDialogRegrown:
    """A dialog that a shorter terminal scrolled shows the rows above its
    first stop again when rows come back, though its cursor never moved."""

    @pytest.mark.parametrize("placement,shrunk", [("inline", 7), ("box", 10)])
    async def test_the_label_above_the_picked_option_shows_again(self, placement: str, shrunk: int):
        dialog = Dialog(
            "T",
            fields=[
                RadioField("m", "Mode", options=["a", "b", "c", "d"], default="a"),
                CheckboxField("c", "Cache"),
                CheckboxField("k", "Keep"),
            ],
            placement=placement,
        )
        dialog.buttons = [ButtonConfig("OK"), ButtonConfig("Cancel")]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session(rows=30) as (session, inp):
            session._resizes._delay = 0.02

            def resize(rows: int) -> None:
                session.app.output.resize(rows=rows)
                session.app.invalidate()

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await wait_until(lambda: on_screen(session, "Mode"))
                resize(shrunk)
                await wait_until(lambda: not on_screen(session, "Mode"))
                resize(14)  # back, though not in full
                await wait_until(lambda: on_screen(session, "Mode"))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)


class TestOneOpeningAtATime:
    """A dialog answers once per opening, and opens in one place at a time."""

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_two_enters_in_one_read_run_the_handler_once(self, placement: str):
        """The first Enter sets the result; the second, read before the
        dialog is taken down, clicked again: the Save ran twice."""
        saves: list[str] = []
        results: list[Any] = []
        dialog = Dialog("Save settings?", placement=placement)

        def save() -> None:
            saves.append("saved")
            dialog.set_result("saved")

        dialog.buttons = [ButtonConfig("Save", handler=save)]

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER + ENTER)
                await wait_until(lambda: results == ["saved"])
                await asyncio.sleep(0.05)
                assert saves == ["saved"]

            await run_with(session, handler, script)

    async def test_a_dialog_open_in_one_session_is_refused_in_another(self):
        """Its result belongs to one opening: shown on two sessions at
        once, a press in one answered the other, and the first waited on."""
        shared = Dialog("Confirm", "Sure?", [ButtonConfig("Yes", result=True)])
        sessions: dict[str, tuple[ThinkingPromptSession, PipeInput]] = {}
        results: dict[str, Any] = {}

        async def one(name: str) -> None:
            with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
                session = ThinkingPromptSession()
                sessions[name] = (session, inp)

                async def handler(text: str) -> None:
                    try:
                        results[name] = await session.show_dialog(shared)
                    except RuntimeError as exc:
                        results[name] = str(exc)

                await session.run_async(handler)

        tasks = [asyncio.create_task(one("A")), asyncio.create_task(one("B"))]
        try:
            await wait_until(lambda: len(sessions) == 2 and all(waiting_for_input(s) for s, _ in sessions.values()))
            (a, a_keys), (b, b_keys) = sessions["A"], sessions["B"]
            a_keys.send_text("go" + ENTER)
            await wait_until(lambda: dialog_rendered(a))
            b_keys.send_text("go" + ENTER)
            await wait_until(lambda: "B" in results)
            assert "still open or closing in another session" in results["B"]
            assert not dialog_open(b)
            a_keys.send_text(ENTER)
            await wait_until(lambda: results.get("A") is True)
        finally:
            for session, _ in sessions.values():
                session.exit()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)

    async def test_a_dialog_closing_in_one_session_is_refused_in_another(self):
        """O7 (o7_two_sessions): B's show_dialog() got a CancelledError nobody sent."""
        with create_pipe_input() as ia, create_pipe_input() as ib:
            with create_app_session(input=ia, output=DummyOutput()):
                a = ThinkingPromptSession()
            with create_app_session(input=ib, output=DummyOutput()):
                b = ThinkingPromptSession()
            async with a, b:
                d = Dialog("Q", "pick", [ButtonConfig("One", result="one")])
                ta = asyncio.create_task(a.show_dialog(d))
                await wait_until(lambda: dialog_rendered(a))
                d.set_result("one")
                # Awaited here, not through wait_for (a task of its own would
                # start after A's cleanup): it starts before A's task resumes.
                # A watchdog cancels this task instead, should it hang.
                task = asyncio.current_task()
                assert task is not None
                watchdog = asyncio.get_running_loop().call_later(2, task.cancel)
                try:
                    with pytest.raises(RuntimeError, match="still open or closing in another session"):
                        await b.show_dialog(d)
                finally:
                    watchdog.cancel()
                assert await asyncio.wait_for(ta, timeout=2) == "one"

    async def test_a_late_set_result_from_an_earlier_opening_answers_nothing(self):
        """O9-3's remainder: a check a button started answered the next opening."""
        release = asyncio.Event()
        results: list[Any] = []
        dialog = Dialog("Check", "Run it?")

        async def late() -> None:
            await release.wait()
            dialog.set_result("late")

        dialog.buttons = [ButtonConfig("Check", handler=lambda: asyncio.ensure_future(late()) and None)]

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)  # the check starts
                await asyncio.sleep(0.05)
                inp.send_text(ESCAPE)
                await wait_until(lambda: len(results) == 1)
                await wait_until(lambda: dialog_rendered(session))
                release.set()
                await asyncio.sleep(0.05)
                assert dialog_open(session)
                inp.send_text(ESCAPE)
                await wait_until(lambda: len(results) == 2)
                assert results == [None, None]

            await run_with(session, handler, script)

    async def test_a_copy_taken_while_it_was_open_shows_once_it_has_closed(self):
        """Review 6 finding 8c (p10_copy): a copy.copy() of an open dialog
        (a variant for the next step, made in its handler) kept its show,
        and showing the copy once that had ended raised "still open or
        closing in another session"."""
        dialog = Dialog("Step 1", "Go on?", [ButtonConfig("Yes", result=True), ButtonConfig("No", result=False)])
        with piped_session() as (session, inp):
            async with session:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                step2 = copy.copy(dialog)
                step2.title = "Step 2"
                inp.send_text(ENTER)
                assert await asyncio.wait_for(shown, timeout=2) is True
                shown = asyncio.ensure_future(session.show_dialog(step2))
                await wait_until(lambda: dialog_rendered(session) or shown.done())
                inp.send_text(RIGHT + ENTER)  # No
                assert await asyncio.wait_for(shown, timeout=2) is False


class TestAKeptDialogWhoseHandlerPrints:
    """Review 7 (R7-1): one Dialog kept across two shows, whose button
    handler prints a line and then sets the result. Before prompt_toolkit
    3.0.39 a print left the first show's scope in the context the app
    handles keys in, so the second show's own Escape was taken for late
    work of the first and answered nothing. This guards the floor."""

    async def test_escape_closes_its_second_show(self):
        def save() -> None:
            session.add_success("Saved.")
            dialog.set_result("saved")

        dialog = Dialog("Settings", "Save the settings?", [ButtonConfig("Save", handler=save), ButtonConfig("Close", result="closed")])
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))
            results.append("second show")
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)  # Save: prints, then answers
                await wait_until(lambda: results == ["saved", "second show"])
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: len(results) == 3)
                assert results == ["saved", "second show", None]

            await run_with(session, handler, script)


class TestADialogShownAgainInTheBlockItsButtonStarted:
    """Review 6 finding 3 (p04b): a launcher kept as one Dialog, whose
    Start button starts the task that runs the session's next block. The
    app handled every key in the context of whoever entered the block,
    which carried the launcher's earlier show: shown again in that block,
    its own Escape and result= buttons were taken for late work of that
    show, and answered nothing (shown by a task, nothing got out of it)."""

    @staticmethod
    async def _blocks(
        launcher: Dialog,
        next_block: Callable[[ThinkingPromptSession, PipeInput], Awaitable[None]],
        *,
        to_start: str = ENTER,
    ) -> None:
        """Block 1 shows ``launcher``; ``to_start`` presses its Start
        button, which starts the task that runs ``next_block`` once block
        1 has ended. Waits for that task."""
        started: list[asyncio.Task[None]] = []
        first_ended = asyncio.Event()

        async def chat() -> None:
            await first_ended.wait()
            await next_block(session, inp)

        def start() -> None:
            launcher.set_result("start")
            started.append(asyncio.ensure_future(chat()))

        launcher.buttons = [ButtonConfig("Start", handler=start), ButtonConfig("Quit", result="quit")]
        with piped_session() as (session, inp):
            async with session:
                shown = asyncio.ensure_future(session.show_dialog(launcher))
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(to_start)
                assert await asyncio.wait_for(shown, timeout=2) == "start"
            first_ended.set()
            await asyncio.wait_for(started[0], timeout=10)

    @pytest.mark.parametrize(("keys", "answer"), [(ESCAPE, None), (RIGHT + ENTER, "quit")], ids=["escape", "result-button"])
    async def test_shown_by_a_task_its_own_keys_answer_it(self, keys: str, answer: Any):
        launcher = Dialog("Launcher", "What now?")

        async def next_block(session: ThinkingPromptSession, inp: PipeInput) -> None:
            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(launcher))  # a task of the app's
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(keys)
                await wait_until(shown.done)
                assert shown.result() == answer
                inp.send_text(CTRL_D)  # the user can leave
                await wait_until(run.done)

            await run_with(session, lambda text: None, script)

        await self._blocks(launcher, next_block)

    async def test_shown_by_the_blocks_handler_escape_answers_it(self):
        launcher = Dialog("Launcher", "What now?")
        results: list[Any] = []

        async def next_block(session: ThinkingPromptSession, inp: PipeInput) -> None:
            async def handler(text: str) -> None:
                results.append(await session.show_dialog(launcher))

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("menu" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

        await self._blocks(launcher, next_block)

    async def test_work_the_blocks_handler_starts_answers_it(self):
        """An auto-dismiss the handler starts as it shows the launcher
        again is the block's own work, not the earlier show's."""
        launcher = Dialog("Launcher", "What now?")
        results: list[Any] = []

        async def next_block(session: ThinkingPromptSession, inp: PipeInput) -> None:
            async def handler(text: str) -> None:
                async def dismiss() -> None:
                    await wait_until(lambda: dialog_rendered(session))
                    launcher.set_result("timed out")

                dismissing = asyncio.ensure_future(dismiss())
                results.append(await session.show_dialog(launcher))
                await dismissing

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("menu" + ENTER)
                await wait_until(lambda: results == ["timed out"])

            await run_with(session, handler, script)

        await self._blocks(launcher, next_block)

    async def test_a_button_of_its_own_body_answers_it(self):
        """A prompt_toolkit Button in a custom body runs its handler as a
        key's: shown again, its set_result() answers the show that's open."""
        launcher = Dialog("Launcher")
        launcher.body = Button("Details", handler=lambda: launcher.set_result("details"))
        results: list[Any] = []

        async def next_block(session: ThinkingPromptSession, inp: PipeInput) -> None:
            async def handler(text: str) -> None:
                results.append(await session.show_dialog(launcher))

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("menu" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)  # Details has the focus: the body's first
                await wait_until(lambda: results == ["details"])

            await run_with(session, handler, script)

        await self._blocks(launcher, next_block, to_start=TAB + ENTER)


class TestDialogLifetime:
    """A dialog lives only as long as the app that can answer it."""

    @staticmethod
    def _dialog() -> Dialog:
        return Dialog("T", "B", [ButtonConfig("OK", result="ok")])

    async def test_app_exit_ends_a_dialog_opened_outside_the_handler_with_eof_error(self):
        """As prompt_async() does: nothing cancelled the task. (Such a
        dialog used to wait forever once the app exited, and the manager
        kept it, refusing every later dialog.)"""
        background: list[asyncio.Future[Any]] = []

        def handler(text: str) -> None:
            background.append(asyncio.ensure_future(session.show_dialog(self._dialog())))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                session.exit()
                await asyncio.wait_for(run, timeout=2)

            await run_with(session, handler, script)

            (task,) = background
            with pytest.raises(EOFError):
                await asyncio.wait_for(task, timeout=1)
            assert session._dialogs._opening is None

    async def test_app_exit_cancels_the_handler_awaiting_a_dialog(self):
        """The app stopping cancels the running query, whatever it awaits:
        a real cancel (as for its follow-up prompt_async()), and the handler
        ends quietly."""
        seen: list[Any] = []

        async def handler(text: str) -> None:
            try:
                await session.show_dialog(self._dialog())
            except BaseException as exc:
                task = asyncio.current_task()
                seen.append(type(exc))
                if hasattr(task, "cancelling"):  # 3.11+: cancelled by a cancel()
                    seen.append(task.cancelling())  # type: ignore[union-attr]
                raise

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                session.exit()
                await asyncio.wait_for(run, timeout=2)

            await run_with(session, handler, script)

            assert seen[0] is asyncio.CancelledError
            assert seen[1:] in ([], [1])
            assert not any("[ERROR]" in text for text in transcript_texts(session._display))
            assert session._dialogs._opening is None

    async def test_app_exit_cancels_the_handler_whose_sub_task_awaits_a_dialog(self):
        """Tool calls run with gather(), each asking for approval: the
        cancel reaches the dialog through them, and the handler ends
        quietly, not with "Handler error: EOFError"."""
        seen: list[type] = []

        async def approve() -> bool:
            try:
                return await session.yes_no_dialog("Approve", "Run search?")
            except BaseException as exc:
                seen.append(type(exc))
                raise

        async def handler(text: str) -> None:
            await asyncio.gather(approve())

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_open(session))
                session.exit()
                await asyncio.wait_for(run, timeout=2)

            await run_with(session, handler, script)

            assert seen == [asyncio.CancelledError]
            assert not any("[ERROR]" in text for text in transcript_texts(session._display))

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_the_last_frame_leaves_out_an_open_dialog(self, placement: str):
        """Nobody can answer it any more: it isn't left in the scrollback,
        as open thinking boxes and the status bar aren't."""
        dialog = Dialog("Unanswered", "Still open", [ButtonConfig("OK")], placement=placement)  # type: ignore[arg-type]
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                assert any("Still open" in line for line in screen_lines(session))

                frame = done_frame(session)

                assert any(line.startswith(">>>") for line in frame)
                for text in ("Unanswered", "Still open", "OK"):
                    assert not any(text in line for line in frame), frame
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_the_last_frame_leaves_out_an_open_dropdown_menu(self, placement: str):
        dialog = Dialog(
            "Colors",
            fields=[DropdownField("c", "Color", options=["crimson", "olive", "teal"])],
            placement=placement,  # type: ignore[arg-type]
        )
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(lambda: any("olive" in line for line in screen_lines(session)))

                frame = done_frame(session)

                for text in ("crimson", "olive", "teal", "Color"):
                    assert not any(text in line for line in frame), frame
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)

    async def test_show_dialog_after_exit_raises(self):
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                session.exit()
                await asyncio.wait_for(run, timeout=2)

            await run_with(session, lambda text: None, script)

            with pytest.raises(RuntimeError, match="needs a running session"):
                await asyncio.wait_for(session.show_dialog(self._dialog()), timeout=1)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("awaits", ["directly", "wait_for", "gather", "a_task"])
    async def test_a_button_read_with_the_ctrl_c_that_closes_its_dialog_does_nothing(
        self, placement: str, awaits: str
    ):
        """Review 7 finding 2: Ctrl+C and Enter read together at a dialog
        the query awaits. Ctrl+C cancelled the query, which ended the show
        at once, but the dialog was marked closed a loop turn later: the
        Enter ran its focused button's handler (a deploy after Ctrl+C). On
        Python 3.10 and 3.11 a handler awaiting the show through
        asyncio.wait_for() still ran it: the cancel reached the show a loop
        step late. Ctrl+C now closes the dialog in its own turn, with
        escape_result, and the Enter read with it finds it answered (G5),
        however the handler awaits the show."""
        ran: list[str] = []
        got: list[Any] = []
        dialog = Dialog("Deploy", "Deploy to production?", placement=placement, escape_result="kept")
        dialog.buttons = [
            ButtonConfig("Deploy", handler=lambda: (ran.append("deploy"), dialog.set_result(True)), focused=True),
            ButtonConfig("Cancel", result=False),
        ]

        async def show() -> Any:
            if awaits == "wait_for":
                return await asyncio.wait_for(session.show_dialog(dialog), timeout=10)
            if awaits == "gather":
                (result,) = await asyncio.gather(session.show_dialog(dialog))
                return result
            if awaits == "a_task":
                return await asyncio.create_task(session.show_dialog(dialog))
            return await session.show_dialog(dialog)

        async def handler(text: str) -> None:
            got.append(await show())

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                opening = dialog._opening
                assert opening is not None
                await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                inp.send_text(CTRL_C + ENTER)  # one write: one read
                await wait_until(lambda: not dialog_open(session) and waiting_for_input(session))
                assert got == ["kept"]
                assert ran == []

            await run_with(session, handler, script)


class TestInlineDialogs:
    """Inline dialogs: rows between the prompt and the status bar."""

    @staticmethod
    def _dialog(**kwargs: Any) -> Dialog:
        return Dialog(
            "Delete 3 files?",
            "This can't be undone.",
            [ButtonConfig("Delete", result="delete"), ButtonConfig("Keep", result="keep")],
            placement="inline",
            **kwargs,
        )

    async def test_no_padding_when_the_layout_has_spare_height(self):
        """Regression: _AtMost used to let HSplit distribute spare layout
        height to the inline dialog, padding it with blank rows up to
        MAX_ROWS instead of sizing to its actual content (in any render
        with rows to spare)."""
        from prompt_toolkit.layout import Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.layout import walk

        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        # Every row under the prompt free: the layout gets the 40 rows the
        # dialog doesn't fill.
        with piped_session(rows=40, below_cursor=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                where = session.app.renderer.last_rendered_screen.visible_windows_to_write_positions
                view = session._dialog_manager.inline_view
                text_windows = [
                    c for c in walk(view.container)
                    if isinstance(c, Window) and isinstance(c.content, FormattedTextControl)
                ]
                hint_window = text_windows[-1]  # title, body, ..., hint: hint is last
                last_action = view.actions[-1].window
                # One blank spacer row, then the hint, directly below the
                # last action's one row — not padded out toward MAX_ROWS.
                assert where[hint_window].ypos == where[last_action].ypos + 2
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["delete"])

            await run_with(session, handler, script)

    async def test_drawn_below_the_prompt_and_above_the_status_bar(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                where = session.app.renderer.last_rendered_screen.visible_windows_to_write_positions
                prompt, status = prompt_and_status_rows(session)
                action = session._dialog_manager.inline_view.actions[0].window
                assert prompt < where[action].ypos < status
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["delete"])

            await run_with(session, handler, script)

    async def test_arrows_and_enter_choose_an_action(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + ENTER)
                await wait_until(lambda: results == ["keep"])

            await run_with(session, handler, script)

    async def test_a_digit_chooses_directly(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("2")
                await wait_until(lambda: results == ["keep"])

            await run_with(session, handler, script)

    async def test_escape_closes_an_escapable_dialog(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_escape_is_ignored_when_not_escapable(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog(escapable=False)))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ESCAPE)
                await asyncio.sleep(1.0)  # past prompt_toolkit's Escape timeout
                assert results == [] and inline_open(session)
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["delete"])

            await run_with(session, handler, script)

    async def test_typing_does_not_reach_the_prompt_and_focus_returns(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(self._dialog()))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("x")
                await asyncio.sleep(0.1)
                assert session._default_buffer.text == ""
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["delete"])
                # Keys are handled in order: "x" was handled before Enter.
                assert session._default_buffer.text == ""
                assert not inline_open(session)
                assert session.app.layout.has_focus(session._default_buffer)

            await run_with(session, handler, script)

    async def test_session_default_placement_applies(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            dialog = Dialog("Go?", "", [ButtonConfig("Yes", result="yes")])
            results.append(await session.show_dialog(dialog))

        with piped_session(dialog_placement="inline") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: inline_open(session) and dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["yes"])

            await run_with(session, handler, script)

    async def test_text_field_body_keeps_its_keys_and_tab_reaches_the_actions(self):
        from prompt_toolkit.widgets import TextArea

        results: list[Any] = []
        field = TextArea(multiline=False)

        async def handler(text: str) -> None:
            def submit() -> None:
                dialog.set_result(field.text)

            dialog = Dialog(
                "Name", field, [ButtonConfig("Submit", handler=submit), ButtonConfig("Cancel")],
                placement="inline",
            )
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("a1")  # a digit types into the field, not "run action 1"
                await wait_until(lambda: field.text == "a1")
                inp.send_text(TAB + ENTER)  # Tab to "1. Submit"
                await wait_until(lambda: results == ["a1"])

            await run_with(session, handler, script)

    async def test_ctrl_c_closes_the_dialog_and_the_handler_goes_on(self):
        """Ctrl+C closes an inline dialog as Escape does (its rows go), and
        the handler gets its escape_result (None here): it isn't cancelled."""
        got: list[Any] = []

        async def handler(text: str) -> None:
            got.append(await session.show_dialog(self._dialog()))
            got.append("went on")

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(CTRL_C)
                await wait_until(lambda: not dialog_open(session) and waiting_for_input(session))
                assert got == [None, "went on"]
                assert not inline_open(session)

            await run_with(session, handler, script)

    async def test_app_exit_ends_an_inline_dialog_with_eof_error(self):
        background: list[asyncio.Future[Any]] = []

        def handler(text: str) -> None:
            background.append(asyncio.ensure_future(session.show_dialog(self._dialog())))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: inline_open(session))
                session.exit()
                await asyncio.wait_for(run, timeout=2)

            await run_with(session, handler, script)

            (task,) = background
            with pytest.raises(EOFError):
                await asyncio.wait_for(task, timeout=1)
            assert not inline_open(session)

    async def test_inline_dropdown_starts_on_the_default(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.choice_dialog(
                "Theme", "Pick:", ["Light", "Dark", "System"], default="Dark", placement="inline"
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + ENTER)
                await wait_until(lambda: results == ["System"])

            await run_with(session, handler, script)

    async def test_long_inline_list_scrolls_with_the_cursor(self):
        from thinking_prompt.dialog_inline import MAX_ROWS

        options = [f"option {i}" for i in range(1, 31)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.choice_dialog("Pick", "", options, placement="inline"))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                target = session._dialog_manager.inline_view.actions[20].window
                inp.send_text(DOWN * 20)
                await wait_until(lambda: session.app.layout.has_focus(target))

                # ScrollablePane copies every child window's write position into
                # the real screen, scrolled-off ones included (at an adjusted
                # ypos) — so target merely being in visible_windows doesn't mean
                # the pane has scrolled to it yet in the last rendered frame.
                # Wait for the rendered positions themselves to show the
                # cursor row between the prompt and the status bar.
                found: dict[str, Any] = {}

                def scrolled() -> bool:
                    where = session.app.renderer.last_rendered_screen.visible_windows_to_write_positions
                    prompt = next(
                        (w for w in where
                         if isinstance(w.content, BufferControl)
                         and w.content.buffer is session._default_buffer),
                        None,
                    )
                    status = next((w for w in where if w.style == "class:status"), None)
                    if prompt is None or status is None or target not in where:
                        return False
                    if not (where[prompt].ypos < where[target].ypos < where[status].ypos):
                        return False
                    found["where"], found["prompt"], found["status"] = where, prompt, status
                    return True

                await wait_until(scrolled, timeout=3.0)
                where, prompt, status = found["where"], found["prompt"], found["status"]
                # The dialog stays small: title, separator, at most MAX_ROWS
                # rows, blank, hint.
                assert where[status].ypos - where[prompt].ypos <= MAX_ROWS + 5
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["option 21"])

            await run_with(session, handler, script)

    async def test_a_long_text_body_is_drawn_in_full(self):
        """A text body has no cursor stops: it's drawn above the scrolling
        region, and when it fits the terminal it's drawn in full (not cut to
        MAX_ROWS); the actions below it stay reachable."""
        body = [f"body line {i}" for i in range(1, 21)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.yes_no_dialog(
                "Delete?", "\n".join(body), placement="inline"
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await wait_until(lambda: cursor_row(session) == "❯ 1. Yes")
                prompt, status = prompt_and_status_rows(session)
                between = screen_lines(session)[prompt + 1:status]
                assert body[0] in between and body[-1] in between, between
                start = between.index(body[0])
                assert between[start:start + len(body)] == body
                inp.send_text(DOWN + ENTER)  # 2. No
                await wait_until(lambda: results == [False])

            await run_with(session, handler, script)

    async def test_a_short_terminal_still_draws_the_cursor_row(self):
        """In an 8-row terminal the dialog is squeezed: the blank rows give
        way, but the scrolling region keeps one row, the cursor row."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.yes_no_dialog(
                "Delete?", "3 files", placement="inline"
            ))

        with piped_session(rows=8) as (session, inp):

            def cursor_drawn(row: str) -> bool:
                lines = screen_lines(session)
                if row not in lines:
                    return False
                prompt, status = prompt_and_status_rows(session)
                return prompt < lines.index(row) < status

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await wait_until(lambda: "Delete?" in screen_lines(session))
                assert cursor_drawn("❯ 1. Yes"), screen_lines(session)
                inp.send_text(DOWN)
                await wait_until(lambda: cursor_drawn("❯ 2. No"))
                inp.send_text(ENTER)
                await wait_until(lambda: results == [False])

            await run_with(session, handler, script)

    async def test_an_inline_dialog_with_no_room_takes_no_enter(self):
        """O1, inline: at 5 rows the dialog isn't drawn, and Enter answered it."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.yes_no_dialog(
                "Delete files?", "This removes 3 files.", placement="inline"
            ))

        with piped_session(rows=5, columns=70) as (session, inp):
            frames = record_dialog_frames(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: len(frames) > 0)
                assert not on_frame(frames[-1], "Yes"), frames[-1]  # not drawn
                counter = KeyCounter(session)
                inp.send_text(ENTER)
                await counter.reaches(1)
                assert dialog_open(session)
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [False])

            await run_with(session, handler, script)

    async def test_a_tall_text_field_scrolls_with_its_own_cursor(self):
        """A text field taller than the region, as the first stop: moving
        its text cursor up doesn't pull the region back toward its top
        (which kept the cursor pinned to the bottom row)."""
        from prompt_toolkit.widgets import TextArea

        field = TextArea(text="\n".join(f"line {i}" for i in range(1, 31)))
        field.buffer.cursor_position = field.document.translate_row_col_to_index(19, 0)
        results: list[Any] = []

        async def handler(text: str) -> None:
            dialog = Dialog("Notes", field, [ButtonConfig("OK", result="ok")], placement="inline")
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            def text_cursor_on(line: str) -> int | None:
                """The text cursor's rendered row, if it's on ``line``."""
                screen = session.app.renderer.last_rendered_screen
                point = screen.cursor_positions.get(field.window) if screen else None
                lines = screen_lines(session)
                if point is None or point.y >= len(lines) or lines[point.y] != line:
                    return None
                prompt, status = prompt_and_status_rows(session)
                return point.y if prompt < point.y < status else None

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                await wait_until(lambda: text_cursor_on("line 20") is not None)
                bottom = text_cursor_on("line 20")  # opened: line 20 on the region's last row
                inp.send_text(UP * 3)
                await wait_until(lambda: text_cursor_on("line 17") is not None)
                assert text_cursor_on("line 17") == bottom - 3, screen_lines(session)
                inp.send_text(TAB + ENTER)  # 1. OK
                await wait_until(lambda: results == ["ok"])

            await run_with(session, handler, script)

    async def test_back_on_the_first_option_the_text_above_it_shows_again(self):
        """A check list's text scrolls with its options; returning to the
        first option scrolls the region back to its top."""
        options = [f"option {i}" for i in range(1, 15)]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.checklist_dialog(
                "Tools", "Pick any of these\nor none at all", options, placement="inline"
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 13)
                await wait_until(lambda: cursor_row(session) == "❯ [ ] option 14")
                assert "Pick any of these" not in screen_lines(session)  # scrolled off
                inp.send_text(UP * 13)
                await wait_until(lambda: cursor_row(session) == "❯ [ ] option 1")
                lines = screen_lines(session)
                prompt, status = prompt_and_status_rows(session)
                first_option = lines.index("❯ [ ] option 1")
                assert prompt < first_option < status
                above = lines[prompt + 1:first_option]
                assert above[-2:] == ["Pick any of these", "or none at all"], above
                inp.send_text(" " + "1")  # check option 1, then 1. OK
                await wait_until(lambda: results == [["option 1"]])

            await run_with(session, handler, script)


class TestFormFields:
    """A form of fields, then Save / Cancel: inline, one cursor walks them
    all; in a box, the fields come first, then the buttons."""

    async def test_each_show_starts_from_values_as_they_are_then(self):
        """A dialog kept for reuse with values=config: a saved change comes
        back through the config, a cancelled one is gone."""
        config: dict[str, Any] = {"c": False}
        dialog = Dialog(
            "T",
            fields=[CheckboxField("c", "Cache"), CheckboxField("k", "Keep")],
            values=config,
            placement="box",
        )
        dialog.buttons = [
            ButtonConfig("Save", handler=lambda: dialog.set_result(dialog.values)),
            ButtonConfig("Cancel"),
        ]
        results: list[Any] = []

        async def handler(text: str) -> None:
            values = await session.show_dialog(dialog)
            results.append(values)
            if values is not None:
                config.update(values)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(" " + TAB + TAB + ENTER)          # Cache on, Save
                await wait_until(lambda: results == [{"c": True, "k": False}])
                # The handler records its result a few loop turns before the
                # prompt waits again: a line sent sooner is refused (Busy).
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert dialog.values == {"c": True, "k": False}
                inp.send_text(DOWN + " " + TAB + TAB + ENTER)   # Keep on, Cancel
                await wait_until(lambda: len(results) == 2)
                assert results[1] is None
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert dialog.values == {"c": True, "k": False}
                inp.send_text(TAB + TAB + TAB + ENTER)          # Cancel
                await wait_until(lambda: len(results) == 3)

            await run_with(session, handler, script)

    async def test_values_sit_after_their_labels_in_a_wide_terminal(self):
        items = [
            CheckboxField(key="stream", label="Stream", default=True),
            TextField(key="name", label="Name", default="bob"),
        ]
        frame = await first_dialog_frame(
            lambda s: s.show_dialog(settings_form(items, placement="inline")),
            rows=24, columns=120,
        )
        stream = next(line for line in frame if "Stream" in line)
        name = next(line for line in frame if "Name" in line)
        assert stream.index("true") - stream.index("Stream") == len("Stream") + 2
        assert name.index("bob") - name.index("Name") == len("Stream") + 2

    @pytest.mark.parametrize("placement", ["inline", "box"])
    async def test_descriptions_end_before_the_values(self, placement):
        items = [
            DropdownField(
                key="theme", label="Theme", description="Application color scheme",
                options=["Light", "System"], default="System", width=20,
            ),
            TextField(key="name", label="Username", description="Your display name", default="Guest", width=20),
            CheckboxField(
                key="notify", label="Enable Notifications", description="Show desktop notifications", default=True,
            ),
        ]
        frame = await first_dialog_frame(
            lambda s: s.show_dialog(settings_form(items, placement=placement)),
            rows=24, columns=100,
        )
        # Descriptions start where labels do: each ends two columns short
        # of the values, at least.
        row = next(line for line in frame if "Username" in line)
        label_to_value = row.index("Guest") - row.index("Username")
        for description in ("Application color scheme", "Your display name", "Show desktop notifications"):
            assert len(description) + 2 <= label_to_value, (description, frame)

    @pytest.mark.parametrize("align", ["labels", "right"])
    async def test_a_narrow_terminal_cuts_labels_and_keeps_every_value(self, align):
        items = [
            CheckboxField(key="stream", label="Stream responses", default=True),
            DropdownField(key="model", label="Model for summaries", options=["gpt-4o", "o1"], default="o1"),
            TextField(key="name", label="Display name", default="bob"),
        ]
        frame = await first_dialog_frame(
            lambda s: s.show_dialog(settings_form(items, placement="inline", align_values=align)),
            rows=24, columns=24,
        )
        rows = {
            value: next(line.strip().lstrip("❯ ") for line in frame if line.strip().lstrip("❯ ").startswith(label))
            for label, value in (("Stream", "true"), ("Mo", "o1"), ("Dis", "bob"))
        }
        for value, row in rows.items():
            assert value in row, row
            label = row[: row.index(value)].strip()
            assert label.endswith("…"), row  # cut where it didn't fit
            assert len(label) >= 3, row  # and never below 3 columns

    @staticmethod
    def _items() -> list[Any]:
        return [
            SelectField(key="model", label="Model", options=["a", "b", "c"], default="a"),
            CheckboxField(key="stream", label="Stream", default=False),
            TextField(key="name", label="Name", default=""),
        ]

    @staticmethod
    def _editing(session: ThinkingPromptSession) -> bool:
        dm = session._dialog_manager
        opening = dm._opening if dm else None
        return opening is not None and opening.dialog._is_editing()

    async def test_one_cursor_walks_the_settings_then_the_actions(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(self._items(), placement="inline")))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(RIGHT)           # Model: a -> b
                inp.send_text(DOWN + " ")      # Stream: on
                inp.send_text(DOWN + ENTER)    # Name: start editing
                await wait_until(lambda: self._editing(session))
                inp.send_text("bob" + ENTER)   # confirm
                await wait_until(lambda: not self._editing(session))
                inp.send_text(DOWN + ENTER)    # 1. Save
                await wait_until(
                    lambda: results == [{"model": "b", "stream": True, "name": "bob"}]
                )

            await run_with(session, handler, script)

    @staticmethod
    def _with_dropdown() -> Dialog:
        """An inline form: a dropdown (b of a-d) and a checkbox; Save returns the values."""
        return settings_form(
            [
                DropdownField("model", "Model", options=["a", "b", "c", "d"], default="b"),
                CheckboxField("stream", "Stream"),
            ],
            placement="inline",
        )

    async def test_a_dropdown_opens_its_menu_and_enter_keeps_the_choice(self):
        dialog = self._with_dropdown()
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)                 # open the menu
                await wait_until(lambda: on_screen(session, "│d"))
                inp.send_text(DOWN + ENTER)          # c
                await wait_until(lambda: not on_screen(session, "│d"))
                inp.send_text(DOWN + DOWN + ENTER)   # Stream, then 1. Save
                await wait_until(lambda: results == [{"model": "c", "stream": False}])

            await run_with(session, handler, script)

    async def test_escape_with_the_menu_open_closes_only_the_menu(self):
        dialog = self._with_dropdown()
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER + DOWN)          # open the menu, on c
                await wait_until(lambda: on_screen(session, "│d"))
                inp.send_text(ESCAPE)                # b again; the dialog stays
                await wait_until(lambda: not on_screen(session, "│d"))
                assert results == [] and dialog_rendered(session)
                inp.send_text(DOWN + DOWN + ENTER)   # Stream, then 1. Save
                await wait_until(lambda: results == [{"model": "b", "stream": False}])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("key", [TAB, SHIFT_TAB, "1"], ids=["tab", "shift-tab", "digit"])
    async def test_keys_with_the_menu_open_stay_in_the_menu(self, key):
        """Not the dialog's: a Tab, Shift+Tab or digit that got out would move
        the cursor (a row either way) or run an action, and the keys after
        it would act elsewhere."""
        dialog = settings_form(
            [
                CheckboxField("cache", "Cache"),
                DropdownField("model", "Model", options=["a", "b", "c", "d"], default="b"),
                CheckboxField("stream", "Stream"),
            ],
            placement="inline",
        )
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + ENTER)          # Model: open the menu
                await wait_until(lambda: on_screen(session, "│d"))
                inp.send_text(key)
                inp.send_text(DOWN + ENTER)          # c
                inp.send_text(DOWN + DOWN + ENTER)   # Stream, then 1. Save
                await wait_until(lambda: results == [{"cache": False, "model": "c", "stream": False}])

            await run_with(session, handler, script)

    async def test_a_dialog_that_fails_to_open_leaves_no_menu_behind(self):
        dialog = self._with_dropdown()
        failed: list[Exception] = []

        async def handler(text: str) -> None:
            try:
                await session.show_dialog(dialog)
            except ValueError as exc:
                failed.append(exc)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                layout = session.app.layout
                focus = layout.focus

                def refuse_the_dialog(target: Any) -> None:
                    layout.focus = focus  # type: ignore[method-assign]
                    raise ValueError("can't focus")

                layout.focus = refuse_the_dialog  # type: ignore[method-assign]
                inp.send_text("go" + ENTER)
                await wait_until(lambda: failed)
                row = dialog._form.controls[0]._window
                assert not any(f.attach_to_window is row for f in layout.container.floats)
                assert session._dialog_manager.inline_view is None

            await run_with(session, handler, script)

    async def test_the_menu_goes_with_the_dialog(self):
        dialog = self._with_dropdown()
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            def menus() -> list[Any]:
                """The dropdown's menu floats on the session's float layer."""
                row = dialog._form.controls[0]._window
                return [f for f in session.app.layout.container.floats if f.attach_to_window is row]

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER + DOWN)          # open the menu, on c
                await wait_until(lambda: on_screen(session, "│d"))
                assert len(menus()) == 1
                dialog.cancel()                      # closed with the menu open
                await wait_until(lambda: results == [None])
                assert menus() == []
                await wait_until(lambda: waiting_for_input(session))  # the handler returned
                inp.send_text("go" + ENTER)          # shown again: b, no menu
                await wait_until(lambda: dialog_rendered(session))
                assert not on_screen(session, "│d")
                assert dialog.values == {"model": "b", "stream": False}
                inp.send_text(ESCAPE)
                await wait_until(lambda: results == [None, None])

            await run_with(session, handler, script)

    async def test_escape_while_editing_text_only_ends_the_edit(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(self._items(), placement="inline")))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + DOWN + ENTER)
                await wait_until(lambda: self._editing(session))
                inp.send_text("x" + ESCAPE)
                await wait_until(lambda: not self._editing(session), timeout=3)
                inp.send_text(DOWN + ENTER)  # the dialog is still open: 1. Save
                await wait_until(
                    lambda: results == [{"model": "a", "stream": False, "name": ""}], timeout=3
                )

            await run_with(session, handler, script)

    async def test_no_settings_just_the_actions(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form([], placement="inline")))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)  # 1. Save
                await wait_until(lambda: results == [{}])

            await run_with(session, handler, script)

    async def test_box_settings_walk_with_arrows_and_tab_to_the_buttons(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(self._items())))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(RIGHT + DOWN + " ")  # Model: b; Stream: on
                inp.send_text(TAB + TAB + ENTER)   # Name, then the Save button
                await wait_until(lambda: results == [{"model": "b", "stream": True, "name": ""}])

            await run_with(session, handler, script)

    async def test_box_settings_shift_tab_at_the_first_setting_stays_put(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(self._items())))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                # Still on Model after Shift+Tab (not wrapped to the buttons): → changes it.
                inp.send_text(SHIFT_TAB + RIGHT + TAB * 3 + ENTER)  # Model, then Stream, Name and Save
                await wait_until(lambda: results == [{"model": "b", "stream": False, "name": ""}])

            await run_with(session, handler, script)

    async def test_box_settings_tab_from_the_last_check_list_option_reaches_the_buttons(self):
        results: list[Any] = []
        items = [
            CheckboxField(key="stream", label="Stream", default=False),
            ChecklistField(key="tools", label="Tools", options=["search", "code"], default=("search",)),
        ]

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items)))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + DOWN + " ")  # the last option: check "code"
                inp.send_text(TAB + ENTER)        # on to the Save button
                await wait_until(lambda: results == [{"stream": False, "tools": ["search", "code"]}])

            await run_with(session, handler, script)

    async def test_check_and_radio_lists_one_option_per_line(self):
        results: list[Any] = []
        items = [
            ChecklistField(key="tools", label="Tools", options=["search", "code"], default=("search",)),
            RadioField(key="mode", label="Mode", options=["fast", "careful"], default="fast"),
        ]

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items, placement="inline")))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                # Stops: search, code, fast, careful, Save, Cancel
                inp.send_text(DOWN + " ")         # check "code"
                inp.send_text(DOWN + DOWN + " ")  # pick "careful"
                inp.send_text(DOWN + ENTER)       # 1. Save
                await wait_until(
                    lambda: results == [{"tools": ["search", "code"], "mode": "careful"}]
                )

            await run_with(session, handler, script)


class TestSettingsInANarrowBox:
    """At a value column too wide for a box's rows, values end at the rows'
    right edge, and a text field being edited sits where its value was."""

    async def test_editing_text_keeps_the_form_and_the_field_where_the_value_was(self):
        items = [
            TextField(key="name", label="Name", default="bob"),
            CheckboxField(key="stream", label="Stream"),
        ]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items, width=40, align_values=30, placement="box")))

        def from_the_right(text: str) -> int:
            """How far from the end of its row ``text`` starts."""
            line = next(line for line in screen_lines(session) if text in line)
            return len(line) - line.index(text)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                shown = from_the_right("bob")
                inp.send_text(ENTER)
                await wait_until(lambda: TestFormFields._editing(session))
                await settled_renders(session)
                assert on_screen(session, "Stream") and on_screen(session, "Save"), screen_lines(session)
                assert from_the_right("bob") == shown
                inp.send_text("by" + ENTER)
                await wait_until(lambda: not TestFormFields._editing(session))
                inp.send_text(TAB * 2 + ENTER)  # Stream, then Save
                await wait_until(lambda: results == [{"name": "bobby", "stream": False}])

            await run_with(session, handler, script)


class TestBoxTooSmall:
    """A box dialog whose smallest size doesn't fit the terminal draws a
    notice in its place; the dialog stays open, with its keys."""

    ITEMS = [
        CheckboxField(key="s", label="Stream responses", default=True),
        DropdownField(key="m", label="Model for summaries", options=["gpt-4o", "o1"], default="o1"),
        TextField(key="n", label="Display name", default="bob"),
    ]

    @staticmethod
    def _text(frame: list[str]) -> str:
        """The frame's words, rows joined, so a wrapped notice reads as one line."""
        return " ".join(line.strip("│┌└┐┘─| ").strip() for line in frame)

    async def _ask(self, make_dialog: Callable[[ThinkingPromptSession], Any], script_keys: Callable[..., Awaitable[None]], **terminal: Any) -> Any:
        """Open the dialog ``make_dialog`` makes, in a terminal as ``terminal``
        says; ``script_keys(session, inp, frames)`` runs once it's drawn."""
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await make_dialog(session))

        with piped_session(**terminal) as (session, inp):
            frames = record_dialog_frames(session)

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: len(frames) > 0)
                await script_keys(session, inp, frames)
                await wait_until(lambda: len(results) == 1)

            await run_with(session, handler, script)
        return results[0]

    @staticmethod
    def _yes_no(session: ThinkingPromptSession) -> Any:
        return session.yes_no_dialog("Delete files?", "This removes 3 files.", placement="box")

    async def test_a_narrow_terminal_shows_the_notice_not_the_collapsed_box(self):
        shown: list[list[str]] = []

        async def keys(session, inp, frames):
            shown.append(frames[0])
            inp.send_text(ESCAPE)

        await self._ask(self._yes_no, keys, rows=24, columns=12)
        text = self._text(shown[0])
        # 14: the widest button, 12 columns, in the frame (the buttons wrap
        # onto rows down to that).
        assert "too small" in text and "14" in text and "Esc cancels" in text, shown[0]
        assert "Delete" in text  # the title, clipped to the frame

    async def test_escape_cancels_under_the_notice(self):
        async def keys(session, inp, frames):
            inp.send_text(ESCAPE)

        assert await self._ask(self._yes_no, keys, rows=24, columns=12) is False

    async def test_enter_under_the_notice_does_nothing(self):
        """O1 / R5-1c: Enter pressed the dialog's focused button unseen."""
        async def keys(session, inp, frames):
            counter = KeyCounter(session)
            inp.send_text(ENTER)
            await counter.reaches(1)
            assert dialog_open(session)
            inp.send_text(ESCAPE)

        assert await self._ask(self._yes_no, keys, rows=24, columns=12) is False

    async def test_a_box_given_a_width_counts_a_wide_widget_in_its_body(self):
        """A box's width hides its body's minimum: narrower than a Label(
        width=30) in it, it drew an empty frame, no notice and no buttons."""
        shown: list[list[str]] = []

        def make(session):
            body = HSplit([Label("Some text."), Label("fixed", width=30)])
            return session.show_dialog(Dialog("Wide body", body, [ButtonConfig("OK")], width=60))

        async def keys(session, inp, frames):
            shown.append(frames[0])
            inp.send_text(ESCAPE)

        await self._ask(make, keys, rows=24, columns=25)
        text = self._text(shown[0])
        assert "too small" in text and "32" in text, shown[0]

    async def test_left_and_right_do_nothing_under_the_notice(self):
        """The buttons aren't drawn: moving between them would change what
        Enter presses unseen. Enter does nothing either; once the box is
        drawn, the focus is still on Yes."""
        async def keys(session, inp, frames):
            counter = KeyCounter(session)
            inp.send_text(RIGHT)
            inp.send_text(ENTER)
            await counter.reaches(2)
            assert dialog_open(session)
            session.app.output.resize(columns=80)
            session.app.invalidate()
            await wait_until(lambda: dialog_rendered(session))
            inp.send_text(ENTER)

        assert await self._ask(self._yes_no, keys, rows=24, columns=12) is True

    async def test_the_dialog_stays_in_the_layout_under_the_notice(self):
        """Tab and Left/Right between buttons only act on windows drawn, so
        under the notice they do nothing. But the Dialog's own bindings and
        its modality (a modal container above the button) are found through the layout's parent relations, which
        must still reach the dialog from the focused button."""
        found: list[bool] = []

        async def keys(session, inp, frames):
            assert "too small" in self._text(frames[0])
            layout = session.app.layout
            button = session._dialog_manager._box.view.buttons[0].window
            parents = []
            node = layout.get_parent(button)
            while node is not None:
                parents.append(node)
                node = layout.get_parent(node)
            found.append(any(p.is_modal() for p in parents))
            inp.send_text(ESCAPE)

        await self._ask(self._yes_no, keys, rows=24, columns=12)
        assert found == [True]

    async def test_a_dialog_that_ignores_escape_does_not_say_escape_cancels(self):
        shown: list[list[str]] = []

        def make(session):
            return session.show_dialog(Dialog("Sure?", "Really?", [ButtonConfig("Yes", result=1)], escapable=False))

        async def keys(session, inp, frames):
            shown.append(frames[0])
            counter = KeyCounter(session)
            inp.send_text(ENTER)  # under the notice: nothing
            await counter.reaches(1)
            assert dialog_open(session)
            session.app.output.resize(columns=80)
            session.app.invalidate()
            await wait_until(lambda: dialog_rendered(session))
            inp.send_text(ENTER)

        assert await self._ask(make, keys, rows=24, columns=10) == 1
        assert "too small" in self._text(shown[0]) and "Esc" not in self._text(shown[0])

    async def test_a_shrink_drops_it_back_until_it_is_drawn_again(self, quiet_time):
        """Available, then the terminal shrinks: the notice stands in for it,
        Enter does nothing, and drawn again it settles anew."""
        async def keys(session, inp, frames):
            await wait_until(lambda: dialog_rendered(session))
            await asyncio.sleep(quiet_time * 1.5)
            assert session._dialog_manager._opening.state is scopes_module.State.AVAILABLE
            counter = KeyCounter(session)
            session.app.output.resize(columns=12)
            session.app.invalidate()
            await wait_until(lambda: on_screen(session, "too small"))
            inp.send_text(ENTER)
            await counter.reaches(1)
            assert dialog_open(session)
            session.app.output.resize(columns=80)
            session.app.invalidate()
            await wait_until(lambda: on_screen(session, "Yes"))
            inp.send_text(ENTER)  # at once: it settles again
            await counter.reaches(2)
            assert dialog_open(session)
            await asyncio.sleep(quiet_time * 1.5)
            inp.send_text(ENTER)

        assert await self._ask(self._yes_no, keys, rows=24, columns=80) is True

    @staticmethod
    async def _edit_through_a_notice(
        session: ThinkingPromptSession, inp: PipeInput, dialog: Dialog, edit: list[str]
    ) -> KeyCounter:
        """Once ``dialog`` (shown in a 26 × 85 terminal) is available: its
        first field's edit opened (Enter) and the keys ``edit`` sent to it, the
        terminal shrunk to 4 × 9 until a notice stands in for the form,
        then grown back. Returns at the first frame that draws the form
        again, with a key counter."""
        await wait_until(lambda: dialog_rendered(session))
        opening = dialog._opening
        assert opening is not None
        await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
        counter = KeyCounter(session)
        inp.send_text(ENTER)
        await wait_until(dialog._is_editing)
        inp.send_text("".join(edit))
        await counter.reaches(1 + len(edit))
        session.app.output.resize(rows=4, columns=9)
        session.app.invalidate()
        await wait_until(lambda: opening.notice_shown)
        session.app.output.resize(rows=26, columns=85)
        session.app.invalidate()
        await wait_until(lambda: opening.shown)
        return counter

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_text_edit_drawn_again_after_a_notice_waits_the_quiet_time(
        self, quiet_time: float, placement: str
    ):
        """Review 7 finding 7: a text field being edited, the terminal
        shrunk to the notice and grown back: a letter and Enter right after
        the first frame that drew the form again went into the edit and
        committed it (old-newZ). Drawn again, the edit settles as the
        dialog does; after the quiet time Enter commits it."""
        dialog = settings_form([TextField("key", "Label", default="old")], placement=placement)
        with piped_session(rows=26, columns=85) as (session, inp):
            async with session:
                show = asyncio.ensure_future(session.show_dialog(dialog))
                try:
                    counter = await self._edit_through_a_notice(session, inp, dialog, list("-new"))
                    mark = counter.count
                    inp.send_text("Z" + ENTER)  # at once
                    await counter.reaches(mark + 2)
                    assert dialog._is_editing()
                    assert dialog.values == {"key": "old"}
                    await asyncio.sleep(quiet_time * 1.5)
                    inp.send_text(ENTER)
                    await wait_until(lambda: not dialog._is_editing())
                    assert dialog.values == {"key": "old-new"}
                    assert not show.done()
                finally:
                    dialog.cancel()
                    await asyncio.wait_for(show, 2)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_dropdown_open_when_drawn_again_after_a_notice_waits_the_quiet_time(
        self, quiet_time: float, placement: str
    ):
        """Review 7 finding 7: Enter right after the redraw committed the
        pick of a dropdown whose menu was open through the notice."""
        dialog = settings_form(
            [DropdownField("model", "Model", options=["gpt-4o", "o1", "o3"], default="gpt-4o")],
            placement=placement,
        )
        with piped_session(rows=26, columns=85) as (session, inp):
            async with session:
                show = asyncio.ensure_future(session.show_dialog(dialog))
                try:
                    counter = await self._edit_through_a_notice(session, inp, dialog, [DOWN])
                    mark = counter.count
                    inp.send_text(ENTER)  # at once
                    await counter.reaches(mark + 1)
                    assert dialog._is_editing()
                    assert dialog.values == {"model": "gpt-4o"}
                    await asyncio.sleep(quiet_time * 1.5)
                    inp.send_text(ENTER)
                    await wait_until(lambda: not dialog._is_editing())
                    assert dialog.values == {"model": "o1"}
                    assert not show.done()
                finally:
                    dialog.cancel()
                    await asyncio.wait_for(show, 2)

    async def test_a_short_terminal_shows_the_notice(self):
        shown: list[list[str]] = []

        def make(session):
            return session.message_dialog("Note", "Saved.\nAll done.", placement="box")

        async def keys(session, inp, frames):
            shown.append(frames[0])
            inp.send_text(ESCAPE)

        await self._ask(make, keys, rows=3, columns=80)
        text = self._text(shown[0])
        assert "too small" in text and "×4" in text, shown[0]
        assert "Saved." not in text and "OK" not in text

    async def test_growing_the_terminal_brings_the_box_back(self):
        grown: list[list[str]] = []

        async def keys(session, inp, frames):
            assert "too small" in self._text(frames[0])
            session.app.output.resize(columns=80)
            session.app.invalidate()
            await wait_until(lambda: on_screen(session, "Yes"))
            grown.append(screen_lines(session))
            inp.send_text(ENTER)

        assert await self._ask(self._yes_no, keys, rows=24, columns=12) is True
        text = self._text(grown[0])
        assert "This removes 3 files." in text and "Yes" in text and "No" in text
        assert "too small" not in text

    async def test_a_settings_form_in_a_narrow_box_shows_the_notice_then_fits_at_40(self):
        for cols, small in [(12, True), (40, False)]:
            frame = await first_dialog_frame(
                lambda s: s.show_dialog(settings_form(self.ITEMS, placement="box")),
                rows=14, columns=cols,
            )
            text = self._text(frame)
            assert ("too small" in text) is small, frame
            if not small:
                assert "Stream responses" in text and "Save" in text and "Cancel" in text


class TestChecklistDialog:
    async def test_inline(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.checklist_dialog(
                "Tools", "Pick any", ["search", "code", "files"], default=["search"],
                placement="inline",
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                # Stops: search, code, files, OK, Cancel
                inp.send_text(" " + DOWN + " ")  # uncheck search, check code
                inp.send_text(DOWN + DOWN + ENTER)  # 1. OK
                await wait_until(lambda: results == [["code"]])

            await run_with(session, handler, script)

    async def test_box(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.checklist_dialog(
                "Tools", "Pick any", ["search", "code", "files"], default=["search"]
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(" " + DOWN + " ")  # uncheck search, check code
                inp.send_text(TAB + ENTER)  # Tab leaves the list: the OK button
                await wait_until(lambda: results == [["code"]])

            await run_with(session, handler, script)


class TestButtonDialog:
    """One button per option; the dialog returns the option taken."""

    CHOICES = ["Save", "Discard", "Cancel"]

    @pytest.mark.parametrize("keys", [RIGHT, RIGHT * 2 + LEFT], ids=["right", "right-right-left"])
    async def test_box_arrows_move_between_the_buttons(self, keys: str):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.button_dialog("Action", "What to do?", self.CHOICES))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(keys + ENTER)
                await wait_until(lambda: results == ["Discard"])

            await run_with(session, handler, script)

    async def test_inline_a_digit_takes_that_choice(self):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.button_dialog(
                "Action", "What to do?", self.CHOICES, placement="inline"
            ))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("2")
                await wait_until(lambda: results == ["Discard"])

            await run_with(session, handler, script)


class TestBoxButtons:
    """A box's buttons are as wide as their labels need, and wrap onto
    rows when one row doesn't fit the terminal."""

    @staticmethod
    async def _open(session: ThinkingPromptSession, options: list[str]) -> asyncio.Future[Any]:
        shown = asyncio.ensure_future(session.button_dialog("Pick", "Choose one:", options))
        await wait_until(lambda: dialog_rendered(session))
        return shown

    @staticmethod
    def _button_rows(session: ThinkingPromptSession) -> list[str]:
        return [line for line in screen_lines(session) if "<" in line and ">" in line]

    @pytest.mark.parametrize(
        "options",
        [
            ["Save and quit", "Discard changes", "Cancel"],
            ["保存して終了", "キャンセル"],
        ],
        ids=["long", "wide characters"],
    )
    async def test_a_long_label_shows_whole(self, options: list[str]):
        """Each button was 12 columns: "<Save and qu"."""
        with piped_session(rows=20) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, options)
                (row,) = self._button_rows(session)
                for option in options:
                    assert option in row, row
                inp.send_text(ESCAPE)
                assert await asyncio.wait_for(shown, 2) is None

            await run_with(session, lambda text: None, script)

    async def test_a_label_wider_than_the_box_is_cut_and_the_dialog_shows(self):
        """A button takes the box's inside at most, its label cut with "…":
        a label wider than the terminal put the notice in the dialog's
        place. Enter still answers with the whole option."""
        first = "~/projects/thinking-prompt/" + "a" * 50
        second = "~/projects/thinking-prompt/" + "b" * 50
        with piped_session(rows=20, columns=60) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, [first, second])
                lines = screen_lines(session)
                assert not any("Terminal" in line for line in lines), lines
                rows = self._button_rows(session)
                assert len(rows) == 2 and all("…" in row for row in rows), lines
                assert all(len(row) <= 60 for row in screen_rows(session))
                inp.send_text(RIGHT + ENTER)
                assert await asyncio.wait_for(shown, 2) == second

            await run_with(session, lambda text: None, script)

    async def test_buttons_that_fit_stay_on_one_row(self):
        with piped_session(rows=20, columns=60) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, ["Yes", "No", "Maybe"])
                (row,) = self._button_rows(session)
                assert all(name in row for name in ("Yes", "No", "Maybe"))
                inp.send_text(ESCAPE)
                await asyncio.wait_for(shown, 2)

            await run_with(session, lambda text: None, script)

    async def test_buttons_that_dont_fit_one_row_wrap_onto_rows(self):
        """Seven buttons in 60 columns: the box showed only "Terminal too
        small: needs 92×4"."""
        options = [f"Option {i}" for i in range(1, 8)]
        with piped_session(rows=20, columns=60) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, options)
                lines = screen_lines(session)
                assert not any("too small" in line for line in lines), lines
                rows = self._button_rows(session)
                assert len(rows) == 2, lines
                assert [name for row in rows for name in options if name in row] == options
                assert all(len(row) <= 60 for row in screen_rows(session))
                inp.send_text(ESCAPE)
                await asyncio.wait_for(shown, 2)

            await run_with(session, lambda text: None, script)

    @pytest.mark.parametrize("columns", [40, 50, 60])
    async def test_wrapped_rows_keep_a_column_from_the_frame(self, columns: int):
        """Each centred, none flush against the borders while others aren't."""
        options = [f"Option {i}" for i in range(1, 8)]
        with piped_session(rows=20, columns=columns) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, options)
                rows = [row for row in screen_rows(session) if "<" in row and ">" in row]
                assert len(rows) > 1, rows
                for row in rows:
                    assert row[row.index("│") + 1] == " " and row[row.rindex("│") - 1] == " ", rows
                inp.send_text(ESCAPE)
                await asyncio.wait_for(shown, 2)

            await run_with(session, lambda text: None, script)

    async def test_left_and_right_go_through_the_buttons_across_rows(self):
        options = [f"Option {i}" for i in range(1, 8)]
        with piped_session(rows=20, columns=60) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, options)
                inp.send_text(RIGHT * 6)  # to the last, on the second row
                await asyncio.sleep(0.1)
                inp.send_text(RIGHT + LEFT)  # past the last: stays; then back one
                await asyncio.sleep(0.1)
                inp.send_text(ENTER)
                assert await asyncio.wait_for(shown, 2) == "Option 6"

            await run_with(session, lambda text: None, script)

    async def test_left_at_the_first_button_stays(self):
        with piped_session(rows=20) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = await self._open(session, ["One", "Two"])
                inp.send_text(LEFT + ENTER)
                assert await asyncio.wait_for(shown, 2) == "One"

            await run_with(session, lambda text: None, script)


class TestBoxDialogWidth:
    """A box given a width (a number, or "full") is that wide, its frame
    whole, whatever its body holds."""

    @pytest.mark.parametrize("width", [50, "full"])
    @pytest.mark.parametrize("widget", ["button", "label", "lone button", "lone text area"])
    async def test_a_fixed_width_widget_in_the_body_leaves_the_frame_whole(
        self, width: int | str, widget: str
    ):
        """A Button (12 columns), a Label(width=10) or a TextArea(width=10)
        capped the body's width: the right border was drawn mid-box. A
        widget alone in the body keeps its width."""
        body: Any
        if widget == "lone button":
            body = Button("Go")
        elif widget == "lone text area":
            body = TextArea(width=10, height=2)
        else:
            fixed = Button("Go") if widget == "button" else Label("fixed", width=10)
            body = HSplit([Label("Some text above the widget."), fixed])
        dialog = Dialog("Wide", body, [ButtonConfig("OK")], width=width)  # type: ignore[arg-type]
        with piped_session(rows=16, columns=70) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                rows = screen_rows(session)
                (top,) = [row for row in rows if "| Wide |" in row]
                right = top.rindex("┐")
                framed = rows[rows.index(top) + 1:]
                bottom = next(row for row in framed if "└" in row)
                assert bottom.rindex("┘") == right
                for row in framed[:framed.index(bottom)]:
                    assert row.rindex("│") == right, rows
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)


    async def test_inline_a_fixed_width_widget_stays_under_its_text(self):
        """Filling the width is the box's, for its frame: inline, a Button
        in the body stays as wide as the text (it moved to the middle of the
        terminal, a theme's button colour painting the whole row)."""
        text = "Some text above the widget."
        body = HSplit([Label(text), Button("Go")])
        dialog = Dialog("Inline", body, [ButtonConfig("OK")], placement="inline")
        with piped_session(rows=16, columns=80) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                rows = screen_rows(session)
                (text_row,) = [row for row in rows if text in row]
                (go_row,) = [row for row in rows if "Go" in row and "<" in row]
                start = text_row.index(text)
                assert start <= go_row.index("<") and go_row.rindex(">") < start + len(text), rows
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)

    @pytest.mark.parametrize("width", [50, "full", None])
    @pytest.mark.parametrize("widget", ["text area", "radio list"])
    async def test_a_widget_alone_without_a_width_fills_the_box(self, width: int | str | None, widget: str):
        """Only one whose width is capped keeps it: a TextArea with no width
        wrapped its text mid-box, and a RadioList's scrollbar sat mid-box."""
        made: Any = (
            TextArea(text="x" * 200, height=3) if widget == "text area"
            else RadioList([(i, f"option {i}") for i in range(3)])
        )
        dialog = Dialog("Notes", made, [ButtonConfig("Save"), ButtonConfig("Cancel")], width=width)  # type: ignore[arg-type]
        with piped_session(rows=16, columns=70) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                inside = made.window.render_info.window_width
                rows = screen_rows(session)
                (top,) = [row for row in rows if "| Notes |" in row]
                frame_inside = top.rindex("┐") - top.index("┌") - 1
                # The body's padding: a column each side. (The radio list
                # fits, so it draws no scrollbar of its own.)
                assert inside == frame_inside - 2, rows
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)


class TestBoxDropdownMenu:
    """A box dropdown's menu opens under its own row and uses the terminal's room."""

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("width", [None, 60])
    async def test_a_menu_wider_than_the_terminal_shows_its_options_cut(
        self, placement: str, width: int | None
    ):
        """It drew as an empty frame, and options were picked blind."""
        long = "a-long-option-" + "x" * 50
        dialog = Dialog(
            "Pick",
            fields=[DropdownField("c", "Choice", options=["short", long], width=width)],
            placement=placement,  # type: ignore[arg-type]
        )
        with piped_session(rows=16, columns=40) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(lambda: on_screen(session, "short"))
                assert on_screen(session, "a-long-option-")
                assert all(len(row) <= 40 for row in screen_rows(session))
                shown.cancel()
                with suppress(asyncio.CancelledError):
                    await shown

            await run_with(session, lambda text: None, script)

    @staticmethod
    def _items() -> list[Any]:
        return [
            CheckboxField(key="a", label="Stream"),
            CheckboxField(key="b", label="Verbose"),
            DropdownField(key="d", label="Model", options=["alpha", "beta", "gamma"], default="beta"),
            CheckboxField(key="c", label="Cache"),
            CheckboxField(key="e", label="Echo"),
            CheckboxField(key="f", label="Fast"),
            CheckboxField(key="g", label="Debug"),
        ]

    @pytest.mark.parametrize("align", ["labels", "right"])
    async def test_the_menu_opens_under_its_own_row_showing_every_option(self, align):
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(self._items(), placement="box", align_values=align)))

        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 2 + ENTER)
                await wait_until(lambda: on_screen(session, "alpha"))
                lines = screen_lines(session)
                (row,) = [i for i, line in enumerate(lines) if "❯ Model" in line]
                assert "beta" in lines[row]  # its row isn't covered
                assert "┌" in lines[row + 1]
                value = lines[row].index("beta")
                top = lines[row + 1]
                assert top.index("┌") <= value < top.index("┐")  # under the value
                menu = "\n".join(lines[row + 2:row + 5])
                assert [name in menu for name in ("alpha", "beta", "gamma")] == [True] * 3
                assert "└" in lines[row + 5]
                inp.send_text(DOWN + ENTER)  # gamma
                await wait_until(lambda: not on_screen(session, "alpha"))
                inp.send_text(TAB * 5 + ENTER)  # from Model through c, e, f, g to Save
                await wait_until(lambda: results == [{
                    "a": False, "b": False, "d": "gamma", "c": False, "e": False, "f": False, "g": False,
                }])

            await run_with(session, handler, script)

    async def test_a_menu_with_more_options_than_fit_scrolls_and_picks_the_right_one(self):
        options = [f"opt{i}" for i in range(10)]
        items = [
            CheckboxField(key="a", label="Stream"),
            CheckboxField(key="b", label="Verbose"),
            DropdownField(key="d", label="Model", options=options, default="opt0", height=10),
            CheckboxField(key="c", label="Cache"),
        ]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(settings_form(items, placement="box")))

        with piped_session(rows=14) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 2 + ENTER)
                await wait_until(lambda: on_screen(session, "│opt0"))
                frame = "\n".join(screen_lines(session))
                assert "Window too small" not in frame
                inp.send_text(DOWN * 6)
                await wait_until(lambda: on_screen(session, "│opt6"))
                frame = "\n".join(screen_lines(session))
                assert "Window too small" not in frame
                assert "│opt0" not in frame  # scrolled: the menu's first option is out of view
                inp.send_text(ENTER)
                await wait_until(lambda: not on_screen(session, "│opt"))  # the menu closed
                inp.send_text(TAB * 2 + ENTER)
                await wait_until(lambda: results == [{"a": False, "b": False, "d": "opt6", "c": False}])

            await run_with(session, handler, script)


class TestBoxMenuFloatsOnClose:
    async def test_closing_a_dialog_with_its_menu_open_leaves_no_stale_float(self):
        items = [DropdownField(key="d", label="Model", options=["alpha", "beta"], default="beta")]
        closed: list[bool] = []

        async def handler(text: str) -> None:
            await session.show_dialog(settings_form(items, placement="box"))
            closed.append(True)

        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)
                await wait_until(lambda: on_screen(session, "alpha"))
                assert len(session.app.layout.container.floats) > 1
                # Escape would only shut the menu: close the form under it.
                session._dialogs._opening.dialog.cancel()
                await wait_until(lambda: closed == [True])
                assert len(session.app.layout.container.floats) == 1
                await wait_until(lambda: not on_screen(session, "alpha"))

            await run_with(session, handler, script)


class TestSessionRepaintsAfterResizing:
    """The session repaints (clears the screen and scrollback and prints
    the transcript again) once the terminal stops changing size."""

    DELAY = 0.02

    @classmethod
    async def _resize(cls, **size: int) -> int:
        """Resize a running session's terminal (24x80) to ``size``; the
        repaints that follow."""

        async def handler(text: str) -> None:
            pass

        with piped_session(rows=24, columns=80) as (session, inp):
            session._resizes._delay = cls.DELAY
            with patch.object(session, "_repaint_console") as repaint:

                async def script(run: asyncio.Task[None]) -> None:
                    renders = session.app.render_counter
                    session.app.output.resize(**size)
                    session.app.invalidate()
                    await wait_until(lambda: session.app.render_counter > renders)
                    # The repaint, if one was due, has happened.
                    await wait_until(lambda: session._resizes._handle is None)

                await run_with(session, handler, script)
            return repaint.call_count

    async def test_a_narrower_terminal_repaints(self):
        assert await self._resize(columns=60) == 1

    async def test_a_shorter_terminal_repaints(self):
        assert await self._resize(rows=12) == 1

    async def test_a_wider_terminal_repaints(self):
        """A terminal that re-wraps as it widens leaves rows behind too."""
        assert await self._resize(columns=100) == 1


class TestRepaintWhileRunning:
    """A repaint (set_theme(repaint=True), a resize) of a running session is
    one run_in_terminal job: the screen and scrollback cleared and the
    transcript printed in one go."""

    async def test_two_repaints_in_a_row_print_the_transcript_once(self):
        output = _RecordingOutput(24)

        async def handler(text: str) -> None:
            pass

        with create_pipe_input() as inp, create_app_session(input=inp, output=output):
            session = ThinkingPromptSession()

            async def script(run: asyncio.Task[None]) -> None:
                for i in range(30):
                    session.add_response(f"entry {i}")
                await wait_until(lambda: "entry 29\n" in output.text())
                renders = session.app.render_counter
                session._repaint_console()
                session._repaint_console()
                session.add_response("after")  # printed behind both repaints
                await wait_until(lambda: "after\n" in output.text())

                text = output.text()
                assert text.count("\x1b[3J") == 2
                repainted = text[text.rindex("\x1b[3J"):]
                assert [repainted.count(f"entry {i}\n") for i in range(30)] == [1] * 30
                assert repainted.index("entry 29\n") < repainted.index("after\n")
                # The UI is redrawn once a job, not once an entry.
                assert session.app.render_counter - renders < 10

            await run_with(session, handler, script)


class TestClearWhileRunning:
    """clear() of a running session is queued with the prints, as a repaint
    is: a print queued before it lands before the cleared screen, one after
    it on it."""

    async def test_the_screen_clears_between_the_prints_before_and_after_it(self):
        output = _RecordingOutput(24)
        # DummyOutput's erase_screen writes nothing: mark where it happens.
        output.erase_screen = lambda: output.written.append("<ERASE>")  # type: ignore[method-assign]

        async def handler(text: str) -> None:
            pass

        with create_pipe_input() as inp, create_app_session(input=inp, output=output):
            session = ThinkingPromptSession()

            async def script(run: asyncio.Task[None]) -> None:
                session.add_response("before")
                session.clear()
                session.add_response("after")
                await wait_until(lambda: "after\n" in output.text())

                text = output.text()
                cleared = text.rindex("<ERASE>")
                assert "before\n" in text[:cleared]
                assert "before\n" not in text[cleared:]
                assert "after\n" in text[cleared:]
                assert transcript_texts(session._display) == ["after\n"]

            await run_with(session, handler, script)


class TestDialogFields:
    """Fields on any Dialog, driven through a running session."""

    async def test_a_dialog_shown_twice_starts_afresh_with_one_menu_float(self):
        dialog = Dialog(
            "T",
            fields=[DropdownField("d", "Model", options=["alpha", "beta"], default="alpha")],
            width=40,
            placement="box",
        )
        dialog.buttons = [ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values))]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)                 # open the menu
                await wait_until(lambda: on_screen(session, "│beta"))
                inp.send_text(DOWN + ENTER)          # beta
                await wait_until(lambda: not on_screen(session, "│beta"))
                inp.send_text(TAB + ENTER)           # OK
                await wait_until(lambda: results == [{"d": "beta"}])
                assert len(session.app.layout.container.floats) == 1
                # The handler returns after the result is in: a line typed
                # before the loop waits again is refused as busy.
                await wait_until(lambda: waiting_for_input(session))
                inp.send_text("again" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "alpha")   # a new show starts from the default
                inp.send_text(TAB + ENTER)
                await wait_until(lambda: results == [{"d": "beta"}, {"d": "alpha"}])
                assert len(session.app.layout.container.floats) == 1

            await run_with(session, handler, script)

    async def test_tab_during_a_text_edit_keeps_the_edit(self):
        dialog = Dialog(
            "T",
            fields=[TextField("user", "Username"), TextField("pw", "Password")],
            placement="box",
        )
        dialog.buttons = [ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values))]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER + "bob")         # edit the first field
                await wait_until(lambda: on_screen(session, "bob"))
                inp.send_text(TAB)                   # ignored while editing
                inp.send_text(ENTER)                 # keep
                await wait_until(lambda: not dialog._is_editing())
                inp.send_text(TAB + TAB + ENTER)     # Password, then OK
                await wait_until(lambda: results == [{"user": "bob", "pw": ""}])

            await run_with(session, handler, script)

    async def test_tab_with_a_menu_open_keeps_it_open(self):
        dialog = Dialog(
            "T",
            fields=[
                DropdownField("d", "Model", options=["alpha", "beta"], default="alpha"),
                CheckboxField("c", "Cache"),
            ],
            width=40,
            placement="box",
        )
        dialog.buttons = [ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values))]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session(rows=30) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(ENTER)                 # open the menu
                await wait_until(lambda: on_screen(session, "│beta"))
                # Spent in the open menu: a Tab or Shift+Tab that got out
                # would move the cursor, and ↓ or Enter would act elsewhere.
                inp.send_text(TAB + DOWN)            # beta
                inp.send_text(SHIFT_TAB + ENTER)     # kept; the menu closes
                inp.send_text(TAB + TAB + ENTER)     # Cache, then OK
                await wait_until(lambda: results == [{"d": "beta", "c": False}])

            await run_with(session, handler, script)

    async def test_a_text_area_above_the_fields_keeps_its_keys(self):
        area = TextArea(multiline=False)
        dialog = Dialog("T", area, fields=[CheckboxField("on", "On")], placement="box")
        dialog.buttons = [
            ButtonConfig("OK", handler=lambda: dialog.set_result((area.text, dialog.values))),
        ]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("hi")                  # into the text area, where the cursor starts
                inp.send_text(TAB + " ")             # into the field: check it
                inp.send_text(TAB + ENTER)           # past the last field: OK
                await wait_until(lambda: results == [("hi", {"on": True})])

            await run_with(session, handler, script)

    async def test_fields_without_buttons_escape_with_none_keeping_the_edits(self):
        dialog = Dialog("T", fields=[CheckboxField("on", "On")], placement="inline")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "❯ On")
                inp.send_text(" " + ESCAPE)
                await wait_until(lambda: results == [None])
                assert dialog.values == {"on": True}

            await run_with(session, handler, script)

    async def test_tab_enters_a_radio_list_at_its_pick_and_shift_tab_goes_back(self):
        area = TextArea(multiline=False)
        dialog = Dialog(
            "T",
            area,
            fields=[RadioField("m", "Mode", options=["x", "y", "z"], default="z")],
            placement="box",
        )
        dialog.buttons = [
            ButtonConfig("OK", handler=lambda: dialog.set_result((area.text, dialog.values))),
        ]
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text("hi" + TAB)
                # The cursor (❯) is on the picked option, not the first.
                await wait_until(
                    lambda: any("❯" in ln and "(•) z" in ln for ln in screen_lines(session))
                )
                inp.send_text(SHIFT_TAB + "!")
                inp.send_text(TAB + TAB + ENTER)
                await wait_until(lambda: results == [("hi!", {"m": "z"})])

            await run_with(session, handler, script)

    async def test_an_auto_width_box_shows_a_long_label_whole(self):
        label = "Stream responses from the model"
        dialog = Dialog("T", fields=[CheckboxField("a", label)], placement="box")
        dialog.buttons = [ButtonConfig("OK")]
        closed: list[bool] = []

        async def handler(text: str) -> None:
            await session.show_dialog(dialog)
            closed.append(True)

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                line = next(line for line in screen_lines(session) if label in line)
                assert "false" in line
                inp.send_text(ESCAPE)
                await wait_until(lambda: closed == [True])

            await run_with(session, handler, script)

    @staticmethod
    def _radio_and_checkbox(radio_first: bool) -> Dialog:
        """A radio list (picked "b" of a-d) and a checkbox, with OK and Cancel."""
        radio = RadioField("m", "Mode", options=["a", "b", "c", "d"], default="b")
        check = CheckboxField("c", "Cache")
        dialog = Dialog(
            "T", fields=[radio, check] if radio_first else [check, radio], width=40, placement="box",
        )
        dialog.buttons = [
            ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values)),
            ButtonConfig("Cancel"),
        ]
        return dialog

    async def test_shift_tab_from_the_first_button_enters_the_last_field_at_its_pick(self):
        dialog = self._radio_and_checkbox(radio_first=False)
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + TAB)               # Mode, then OK
                inp.send_text(SHIFT_TAB)               # back to Mode, at b
                inp.send_text(UP + " ")                # a, picked
                inp.send_text(TAB + ENTER)             # OK
                await wait_until(lambda: results == [{"c": False, "m": "a"}])

            await run_with(session, handler, script)

    async def test_tab_from_the_last_button_wraps_to_the_first_field_at_its_pick(self):
        dialog = self._radio_and_checkbox(radio_first=True)
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + TAB + TAB)         # Cache, OK, Cancel
                inp.send_text(TAB)                     # round to Mode, at b
                inp.send_text(DOWN + " ")              # c, picked
                inp.send_text(TAB + TAB + ENTER)       # Cache, then OK
                await wait_until(lambda: results == [{"m": "c", "c": False}])

            await run_with(session, handler, script)

    async def test_without_buttons_tab_from_the_last_field_wraps_to_the_first_at_its_pick(self):
        dialog = self._radio_and_checkbox(radio_first=True)
        dialog.buttons = []
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + TAB)               # Cache, then round to Mode, at b
                inp.send_text(DOWN + " " + ESCAPE)     # c, picked
                await wait_until(lambda: results == [None])
                assert dialog.values == {"m": "c", "c": False}

            await run_with(session, handler, script)


def _choice_form(placement: str) -> Dialog:
    """A checkbox, a ChoiceField (picked "y") and a checkbox; OK returns the values."""
    dialog = Dialog(
        "T",
        fields=[
            CheckboxField("a", "A"),
            ChoiceField("c", "Answers", options=["x", "y", "z"], default="y"),
            CheckboxField("b", "B"),
        ],
        width=40,
        placement=placement,
    )
    dialog.buttons = [ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values))]
    return dialog


# From the last field to OK: Tab in a box, ↓ inline (the next stop is the action).
TO_OK = {"box": TAB, "inline": DOWN}


class TestChoiceFieldInAForm:
    """A ChoiceField among other fields works like a radio list: ↑↓ walk its
    options, Space or Enter picks one, and walking past changes nothing."""

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_walking_past_keeps_the_pick(self, placement):
        dialog = _choice_form(placement)
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 4 + TO_OK[placement] + ENTER)   # x, y, z, B, then OK
                await wait_until(lambda: results == [{"a": False, "c": "y", "b": False}])

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_enter_picks_and_the_cursor_stays(self, placement):
        dialog = _choice_form(placement)
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 3)                # z
                await wait_until(lambda: on_screen(session, "❯   z"))
                inp.send_text(ENTER)                   # picks z
                await wait_until(lambda: dialog.values["c"] == "z")
                inp.send_text(UP + ENTER)              # still on z: up to y, picks y
                await wait_until(lambda: dialog.values["c"] == "y")
                assert dialog_open(session)
                inp.send_text(DOWN * 2 + TO_OK[placement] + ENTER)   # z, B, then OK
                await wait_until(lambda: results == [{"a": False, "c": "y", "b": False}])

            await run_with(session, handler, script)

    async def test_space_picks_too(self):
        dialog = _choice_form("box")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + " ")              # x
                await wait_until(lambda: dialog.values["c"] == "x")
                inp.send_text(DOWN * 3 + TAB + ENTER)  # y, z, B, then OK
                await wait_until(lambda: results == [{"a": False, "c": "x", "b": False}])

            await run_with(session, handler, script)


def _choice_alone(
    placement: str, options: list[str] | None = None, text: str = "Pick:", default: str | None = None,
) -> Dialog:
    """A ChoiceField alone under a text body; OK returns its pick."""
    dialog = Dialog(
        "Theme",
        text,
        fields=[ChoiceField("c", "", options=options or ["x", "y", "z"], default=default)],
        placement=placement,
    )
    dialog.buttons = [
        ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values["c"])),
        ButtonConfig("Cancel"),
    ]
    return dialog


class TestChoiceFieldAlone:
    """A ChoiceField alone in its dialog: ↑↓ walk the options, and Enter
    picks the one under the cursor and presses the first button."""

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_enter_picks_the_option_under_the_cursor_and_presses_ok(self, placement):
        dialog = _choice_alone(placement)
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, "❯ x"), screen_lines(session)
                inp.send_text(DOWN)
                await wait_until(lambda: on_screen(session, "❯ y"))
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["y"])

            await run_with(session, handler, script)

    async def test_walking_doesnt_change_the_pick(self):
        dialog = _choice_alone("box")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN + DOWN)             # z, not picked
                await wait_until(lambda: on_screen(session, "❯ z"))
                inp.send_text(TAB + ENTER)             # OK
                await wait_until(lambda: results == ["x"])

            await run_with(session, handler, script)

    async def test_tab_tab_enter_presses_cancel(self):
        dialog = _choice_alone("box")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB + TAB + ENTER)       # OK, Cancel, then press it
                await wait_until(lambda: results == [None])

            await run_with(session, handler, script)

    async def test_shift_tab_from_ok_comes_back_to_the_pick(self):
        dialog = _choice_alone("box", default="y")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(TAB)                     # OK
                await wait_until(lambda: not on_screen(session, "❯ y"))
                inp.send_text(SHIFT_TAB)               # the pick
                await wait_until(lambda: on_screen(session, "❯ y"))
                inp.send_text(UP + ENTER)              # x, picked; then OK
                await wait_until(lambda: results == ["x"])

            await run_with(session, handler, script)

    async def test_inline_down_past_the_last_option_reaches_the_actions(self):
        dialog = _choice_alone("inline")
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN * 3)                # y, z, then on to 1. OK
                await wait_until(lambda: cursor_row(session) == "❯ 1. OK")
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["x"])   # walked past: still x

            await run_with(session, handler, script)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_with_no_buttons_enter_closes_with_the_pick(self, placement):
        dialog = Dialog(
            "Theme", "Pick:", fields=[ChoiceField("c", "", options=["x", "y", "z"])], placement=placement
        )
        results: list[Any] = []

        async def handler(text: str) -> None:
            results.append(await session.show_dialog(dialog))

        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text("go" + ENTER)
                await wait_until(lambda: dialog_rendered(session))
                inp.send_text(DOWN)
                await wait_until(lambda: on_screen(session, "❯ y"))
                inp.send_text(ENTER)
                await wait_until(lambda: results == ["y"])

            await run_with(session, handler, script)


class TestDialogTextAboveFields:
    """A dialog's text above its fields can be read in full when it doesn't
    fit: the body, text and fields alike, scrolls as one, and ↑ on the
    first field reads up through the text, ↓ back down to the fields. In a
    box and inline, however many fields follow it."""

    TEXT = "\n".join(f"instruction {i:02}" for i in range(1, 21))
    FIELDS: dict[str, Callable[[], list[Any]]] = {
        "one text field": lambda: [TextField("name", "Name")],
        "two text fields": lambda: [TextField("name", "Name"), TextField("city", "City")],
        "a choice field": lambda: [ChoiceField("pick", "Pick", options=["xx", "yy", "zz"])],
    }

    @staticmethod
    def _instructions(session: ThinkingPromptSession) -> set[int]:
        return {
            int(line.split("instruction ")[1][:2])
            for line in screen_lines(session)
            if "instruction " in line
        }

    @staticmethod
    async def _keys(session: ThinkingPromptSession, inp: PipeInput, keys: list[str]) -> None:
        """One at a time, each drawn before the next."""
        for key in keys:
            before = session.app.render_counter
            inp.send_text(key)
            await wait_until(lambda: session.app.render_counter > before)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("fields", list(FIELDS))
    async def test_every_line_of_the_text_can_be_read_with_the_arrows(self, placement: str, fields: str):
        made = self.FIELDS[fields]()
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", self.TEXT, [ButtonConfig("OK")], fields=made, max_height=10,
                    placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                assert on_screen(session, made[0].label), screen_lines(session)  # the cursor's field
                seen = self._instructions(session)
                for key in [UP] * 25 + [DOWN] * 25:  # up through the text, and back down
                    await self._keys(session, inp, [key])
                    seen |= self._instructions(session)
                    if key == UP and 1 in seen:
                        # At the top, more ↑ leave it there.
                        assert 1 in self._instructions(session), screen_lines(session)
                assert seen == set(range(1, 21))
                assert on_screen(session, made[-1].label), screen_lines(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_another_key_brings_the_field_back_into_view(self, placement: str):
        """Scrolled up through the text, the field is out of view; Enter
        (to edit it) shows it again, and what's typed lands in it."""
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", self.TEXT, [ButtonConfig("OK")], fields=[TextField("name", "Name")],
                    max_height=10, placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                await self._keys(session, inp, [UP] * 12)
                assert not on_screen(session, "Name"), screen_lines(session)
                inp.send_text(ENTER + "bob" + ENTER)  # edit the field, keep it
                await wait_until(lambda: dialog.values["name"] == "bob")
                await wait_until(lambda: on_screen(session, "Name  bob"))
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_down_scrolls_back_to_the_field_before_moving_on(self, placement: str):
        """Scrolled up past the cursor's field, ↓ scrolls back down a line
        at a time till the field shows; the cursor stays on it, though the
        next field is near."""
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", self.TEXT, [ButtonConfig("OK")],
                    fields=[TextField("name", "Name"), TextField("city", "City")],
                    max_height=10, placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                await self._keys(session, inp, [UP] * 3)
                assert not on_screen(session, "Name"), screen_lines(session)
                top = min(self._instructions(session))
                for _ in range(10):
                    await self._keys(session, inp, [DOWN])
                    top += 1
                    assert min(self._instructions(session)) == top, screen_lines(session)
                    if on_screen(session, "Name"):
                        break
                assert on_screen(session, "Name"), screen_lines(session)
                inp.send_text(ENTER + "bob" + ENTER)  # the cursor is still on Name
                await wait_until(lambda: dialog.values["name"] == "bob")
                dialog.set_result(None)
                await shown


class TestDialogTextAroundAWidget:
    """The same for a body of text around a prompt_toolkit widget that moves
    its own cursor (a RadioList, a TextArea): the body scrolls as one, the
    widget keeps its arrow keys, and past its first and last lines ↑↓ read
    the text around it. In a box and inline."""

    TEXT = TestDialogTextAboveFields.TEXT
    _instructions = staticmethod(TestDialogTextAboveFields._instructions)
    _keys = staticmethod(TestDialogTextAboveFields._keys)
    WIDGETS: dict[str, Callable[[], Any]] = {
        "a text area": lambda: TextArea(text="first\nsecond", height=2),
        "a radio list": lambda: RadioList([(i, f"option {i}") for i in range(3)]),
        "a long radio list": lambda: RadioList([(i, f"option {i}") for i in range(30)]),
    }

    @staticmethod
    async def _open(session: ThinkingPromptSession, widget: Any, placement: str, **kwargs: Any) -> tuple[Dialog, Any]:
        dialog = Dialog(
            "Q", HSplit([Label(TestDialogTextAroundAWidget.TEXT), widget]), [ButtonConfig("OK")],
            max_height=10, placement=placement, width=40, **kwargs,
        )
        shown = asyncio.ensure_future(session.show_dialog(dialog))
        await wait_until(lambda: dialog_rendered(session))
        return dialog, shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("widget", list(WIDGETS))
    async def test_every_line_of_the_text_can_be_read_with_the_arrows(self, placement: str, widget: str):
        made = self.WIDGETS[widget]()
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog, shown = await self._open(session, made, placement)
                seen = self._instructions(session)
                for key in [UP] * 25:  # up through the text
                    await self._keys(session, inp, [key])
                    seen |= self._instructions(session)
                assert seen == set(range(1, 21)), screen_lines(session)
                # The widget's cursor stayed where it was.
                if isinstance(made, RadioList):
                    assert made._selected_index == 0
                else:
                    assert made.document.cursor_position_row == 0
                dialog.set_result(None)
                await shown

    @staticmethod
    def _bar_marks(row: str, after: str) -> list[int]:
        """Columns of scrollbar arrows (^, v) in ``row`` past the text ``after``."""
        start = row.index(after) + len(after)
        return [i for i, ch in enumerate(row) if i >= start and ch in "^v"]

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_widget_in_the_scrolling_body_draws_no_scrollbar_of_its_own(self, placement: str):
        """The body gives it all its rows and scrolls them with the text: its
        own bar never moved, a second, full-length one beside the body's."""
        radio = RadioList([(i, f"option {i}") for i in range(3)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog, shown = await self._open(session, radio, placement)
                await asyncio.sleep(0.2)  # any second draw
                rows = screen_rows(session)
                # The body's own bar (a box's) is the only one: in its column.
                body_bar = {
                    i for row in rows if "instruction" in row for i in self._bar_marks(row, "instruction")
                } if placement == "box" else set()
                for row in rows:
                    if "option" in row:
                        assert set(self._bar_marks(row, "option")) <= body_bar, rows
                dialog.set_result(None)
                await shown

    async def test_a_widget_alone_that_scrolls_itself_draws_its_scrollbar(self):
        radio = RadioList([(i, f"option {i}") for i in range(30)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog("Q", radio, [ButtonConfig("OK")], max_height=10)
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))

                def marks() -> list[int]:
                    return [m for row in screen_rows(session) if "option" in row for m in self._bar_marks(row, "option")]

                await wait_until(lambda: len(marks()) > 0)
                dialog.set_result(None)
                await shown

    async def test_a_dialog_shown_again_keeps_one_scrollbar_per_widget(self):
        from thinking_prompt.dialog_scroll import OverflowScrollbar

        radio = RadioList([(i, f"option {i}") for i in range(3)])
        dialog = Dialog("Q", HSplit([Label(self.TEXT), radio]), [ButtonConfig("OK")], max_height=10)
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                for _ in range(2):
                    shown = asyncio.ensure_future(session.show_dialog(dialog))
                    await wait_until(lambda: dialog_rendered(session))
                    dialog.set_result(None)
                    await shown
        bars = [m for m in radio.window.right_margins if isinstance(m, OverflowScrollbar)]
        assert len(bars) == 1 and not isinstance(bars[0].margin, OverflowScrollbar)

    async def test_a_scrollbar_hidden_by_the_notice_doesnt_keep_redrawing(self):
        radio = RadioList([(i, f"option {i}") for i in range(30)])
        with piped_session(rows=24, columns=10) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog("Q", radio, [ButtonConfig("OK")], max_height=10)
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: any("Terminal" in line for line in screen_lines(session)))
                await asyncio.sleep(0.1)
                before = session.app.render_counter
                await asyncio.sleep(0.3)
                assert session.app.render_counter - before <= 1
                dialog.set_result(None)
                await shown

    async def test_a_widget_alone_with_room_to_spare_draws_no_scrollbar(self):
        radio = RadioList([(i, f"option {i}") for i in range(3)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog("Q", radio, [ButtonConfig("OK")])
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(0.2)  # any second draw
                for row in screen_rows(session):
                    if "option" in row:
                        assert self._bar_marks(row, "option") == [], screen_rows(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("widget", list(WIDGETS))
    async def test_the_view_holds_at_the_top_of_the_text(self, placement: str, widget: str):
        """↑ with the text's first line shown does nothing more: it snapped
        the view back to the widget, so a held ↑ went round and round."""
        made = self.WIDGETS[widget]()
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog, shown = await self._open(session, made, placement)
                await self._keys(session, inp, [UP] * 25)
                assert min(self._instructions(session)) == 1, screen_lines(session)
                for _ in range(3):
                    await self._keys(session, inp, [UP])
                    assert min(self._instructions(session)) == 1, screen_lines(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_the_view_holds_at_the_bottom_of_the_text(self, placement: str):
        radio = RadioList([(i, f"option {i}") for i in range(3)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", HSplit([radio, Label(self.TEXT)]), [ButtonConfig("OK")],
                    max_height=10, placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                await self._keys(session, inp, [DOWN] * 25)
                assert max(self._instructions(session)) == 20, screen_lines(session)
                for _ in range(3):
                    await self._keys(session, inp, [DOWN])
                    assert max(self._instructions(session)) == 20, screen_lines(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_down_scrolls_back_to_the_widget_before_moving_in_it(self, placement: str):
        """Scrolled up past the widget, ↓ scrolls back down a line at a time
        till the widget shows (all of it, as it fits); then it moves in the
        widget, and the view stays."""
        radio = RadioList([(i, f"option {i}") for i in range(3)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog, shown = await self._open(session, radio, placement)
                await self._keys(session, inp, [UP] * 6)
                assert not on_screen(session, "option 0"), screen_lines(session)
                top = min(self._instructions(session))
                for _ in range(10):
                    await self._keys(session, inp, [DOWN])
                    top += 1
                    assert min(self._instructions(session)) == top, screen_lines(session)
                    assert radio._selected_index == 0
                    if on_screen(session, "option 2"):
                        break
                assert on_screen(session, "option 2"), screen_lines(session)
                await self._keys(session, inp, [DOWN])
                assert radio._selected_index == 1
                assert min(self._instructions(session)) == top, screen_lines(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_text_below_the_widget_reads_down_and_back_up(self, placement: str):
        """↓ past the widget's last line reads the text under it; ↑ scrolls
        back up to the widget before moving in it."""
        radio = RadioList([(i, f"option {i}") for i in range(3)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", HSplit([radio, Label(self.TEXT)]), [ButtonConfig("OK")],
                    max_height=10, placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                seen = self._instructions(session)
                for _ in range(25):
                    await self._keys(session, inp, [DOWN])
                    seen |= self._instructions(session)
                assert seen == set(range(1, 21)) and radio._selected_index == 2
                for _ in range(25):
                    await self._keys(session, inp, [UP])
                    if not on_screen(session, "option 2"):
                        assert radio._selected_index == 2
                assert radio._selected_index == 0
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_list_taller_than_the_rows_shown_opens_under_the_text_above_it(self, placement: str):
        """The cursor's row is kept in view, not the whole list: the text
        right above the list shows, as it does above a field, and the list
        scrolls a row at a time as the cursor moves down it."""
        radio = RadioList([(i, f"option {i}") for i in range(30)])
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog, shown = await self._open(session, radio, placement)
                assert 20 in self._instructions(session), screen_lines(session)
                assert on_screen(session, "option 0"), screen_lines(session)
                top = min(self._instructions(session))
                await self._keys(session, inp, [DOWN])
                assert min(self._instructions(session)) == top + 1, screen_lines(session)
                dialog.set_result(None)
                await shown

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_up_while_editing_a_text_field_leaves_the_text_where_it_is(self, placement: str):
        """↑ reads past a widget, not past a field being edited: the text
        field's edit row keeps the key."""
        with piped_session(rows=40) as (session, inp):
            async with session:
                await wait_until(lambda: session.app.is_running)
                dialog = Dialog(
                    "Q", self.TEXT, [ButtonConfig("OK")], fields=[TextField("name", "Name")],
                    max_height=10, placement=placement, width=40,
                )
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: dialog_rendered(session))
                await self._keys(session, inp, [ENTER])  # edit Name
                shown_before = self._instructions(session)
                inp.send_text(UP + "bob" + ENTER)
                await wait_until(lambda: dialog.values["name"] == "bob")
                await settled_renders(session)
                assert self._instructions(session) == shown_before, screen_lines(session)
                dialog.set_result(None)
                await shown


class TestEnterAfterADialog:
    """After a dialog above the prompt exits, the prompt starts its phases
    over: typing goes through at once, Enter waits for a key typed or a
    quiet time. A double-tapped Enter that answered a dialog sent the draft
    under it (`rm -rf build`)."""

    DRAFT = "rm -rf build"

    async def _after_answer(self, quiet_time, keys, expect, *, gap=None, wait=0.0, count=0):
        """Type the draft, ask, answer with Enter, then send ``keys``: the
        key processor handles ``count`` keys for them."""
        got: list[str] = []
        answers: list[Any] = []
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                counter = KeyCounter(session)
                inp.send_text(self.DRAFT)
                await wait_until(lambda: session._default_buffer.text == self.DRAFT)
                ask = asyncio.ensure_future(session.yes_no_dialog("Confirm", "Deploy now?"))
                await wait_until(lambda: dialog_rendered(session))
                await asyncio.sleep(quiet_time * 1.5)
                mark = counter.count
                if gap is None:
                    inp.send_text(ENTER)
                else:
                    if gap == 0.0:
                        inp.send_text(ENTER + ENTER)
                    else:
                        inp.send_text(ENTER)
                        await asyncio.sleep(gap)
                        inp.send_text(ENTER)
                answers.append(await asyncio.wait_for(ask, 2))
                await counter.reaches(mark + (2 if gap is not None else 1))
                if keys is not None:
                    mark = counter.count
                    await asyncio.sleep(wait)
                    inp.send_text(keys)
                    await counter.reaches(mark + count)
                    await asyncio.sleep(0.1)
                expect(got, answers, session)

            await run_with(session, got.append, script)

    @pytest.mark.parametrize("gap", [0.0, 0.05])
    async def test_a_double_tapped_enter_doesnt_send_the_draft_under_the_dialog(self, quiet_time, gap):
        """The Enter that answered the dialog, tapped twice, sent `rm -rf build`.
        (Gap 0.0 is a guard: the dialog's result is set, so it drops the second.)"""

        def expect(got, answers, session):
            assert answers == [True]
            assert got == []
            assert session._default_buffer.text == self.DRAFT

        await self._after_answer(quiet_time, None, expect, gap=gap)

    async def test_typing_after_a_dialog_closes_then_enter_sends_the_whole_draft(self, quiet_time):
        """Guard: typing goes through at once and makes Enter available."""

        def expect(got, answers, session):
            assert got == [self.DRAFT + " now"]

        await self._after_answer(quiet_time, " now" + ENTER, expect, wait=0.0, count=5)

    async def test_enter_after_the_quiet_time_sends_the_draft(self, quiet_time):
        """Guard: a pause makes Enter available."""

        def expect(got, answers, session):
            assert got == [self.DRAFT]

        await self._after_answer(quiet_time, ENTER, expect, wait=quiet_time * 1.5, count=1)

    async def test_a_newline_enter_right_after_a_dialog_closes_waits_too(self, quiet_time):
        """Some terminals (WSL's) send "\\n" for Enter: Ctrl+J, which
        prompt_toolkit turns into Enter. Right after the dialog closed it
        sent the draft."""

        def expect(got, answers, session):
            assert got == []
            assert session._default_buffer.text == self.DRAFT

        await self._after_answer(quiet_time, "\n", expect, wait=0.0, count=2)  # Ctrl+J, then its Enter

    async def test_a_newline_enter_after_the_quiet_time_sends_the_draft(self, quiet_time):
        """Guard: a pause makes it available, as for Enter."""

        def expect(got, answers, session):
            assert got == [self.DRAFT]

        await self._after_answer(quiet_time, "\n", expect, wait=quiet_time * 1.5, count=2)

    async def test_enter_after_a_dialog_that_failed_to_build_sends_the_draft(self, quiet_time):
        """A dialog whose build raised was never drawn: the user saw no
        dialog, yet an Enter right after it did nothing."""

        class Broken(Dialog):
            def build_body(self):
                raise RuntimeError("bug in build_body")

        got: list[str] = []
        with piped_session() as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                inp.send_text(self.DRAFT)
                await wait_until(lambda: session._default_buffer.text == self.DRAFT)
                with pytest.raises(RuntimeError, match="bug in build_body"):
                    await asyncio.wait_for(session.show_dialog(Broken(buttons=[ButtonConfig("OK")])), 2)
                inp.send_text(ENTER)  # at once
                await wait_until(lambda: got == [self.DRAFT])

            await run_with(session, got.append, script)

    @pytest.mark.parametrize(("placement", "rows", "columns"), [("box", 24, 12), ("inline", 5, 70)])
    async def test_enter_right_after_a_dialog_dismissed_under_its_notice_waits(
        self, quiet_time, placement, rows, columns
    ):
        """Review 7 finding 4: a dialog the terminal is too small for shows
        only its notice; Escape dismissed it, and an Enter 0.05 s later
        sent the draft. The user saw the notice and dismissed it: Enter
        waits, as after a dialog drawn."""
        with piped_session(rows=rows, columns=columns) as (session, inp):
            async with session:
                line = asyncio.ensure_future(session.prompt_async())
                try:
                    await wait_until(lambda: waiting_for_input(session))
                    inp.send_text(self.DRAFT)
                    await wait_until(lambda: session._default_buffer.text == self.DRAFT)
                    show = asyncio.ensure_future(
                        session.yes_no_dialog("Confirm", "Deploy now?", placement=placement)
                    )
                    await wait_until(lambda: dialog_open(session))
                    opening = session._dialogs._opening
                    assert opening is not None
                    await wait_until(lambda: opening.notice_shown)
                    inp.send_text(ESCAPE)
                    assert await asyncio.wait_for(show, 2) is False
                    assert not opening.ever_shown  # only its notice was
                    counter = KeyCounter(session)
                    await asyncio.sleep(0.05)
                    inp.send_text(ENTER)
                    await counter.reaches(1)
                    await asyncio.sleep(0.1)
                    assert not line.done()
                    assert session._default_buffer.text == self.DRAFT
                finally:
                    line.cancel()
                    await asyncio.gather(line, return_exceptions=True)

    async def test_a_paste_after_a_dialog_closes_is_typing(self, quiet_time):
        """Review Focus 3 (guard if it passes on the base): a paste is typing."""

        def expect(got, answers, session):
            assert got == [self.DRAFT + " now"]

        await self._after_answer(quiet_time, "\x1b[200~ now\x1b[201~" + ENTER, expect, count=2)  # the paste, Enter


class TestAKeyOnItsWayWhenCodeClosesADialog:
    """Review 7 finding 3: an Escape pressed just before code closes a
    dialog (a timeout, a job that finished) was still on its way when the
    prompt got the keys back: the next key joined it as an Alt key. Enter
    sent the draft (Alt+Enter), a letter was lost (Alt+b moved the cursor
    to the start); an Escape the key processor held reached the prompt as
    a key and ended its hold, so the Enter after it sent the draft. The
    close drops it, as the open does."""

    @staticmethod
    def _reads(inp: PipeInput) -> list[int]:
        """Counts the app's reads of ``inp`` (its input): a lone Escape read
        is held by the input's parser, which waits for a sequence's rest."""
        count = [0]
        read_keys = inp.read_keys

        def counted() -> list[Any]:
            count[0] += 1
            return read_keys()

        inp.read_keys = counted  # type: ignore[method-assign]
        return count

    async def _closed_by_code(
        self, placement: str, escape: str | None, key: str
    ) -> tuple[str | None, str, int]:
        """A draft at a waiting prompt_async(); a background task's dialog,
        settled, closed by code with an Escape just sent, held by the
        input's parser (``escape`` "parser") or the key processor
        ("processor"), or none (None); then ``key`` 0.05 s after the close.
        The line prompt_async() returned (None: it's still waiting), the
        prompt's text and its cursor."""
        with piped_session() as (session, inp):
            reads = self._reads(inp)
            async with session:
                line = asyncio.ensure_future(session.prompt_async())
                try:
                    await wait_until(lambda: waiting_for_input(session))
                    inp.send_text("draft")
                    await wait_until(lambda: session._default_buffer.text == "draft")
                    dialog = Dialog("Working...", buttons=[ButtonConfig("Cancel", result="cancel")],
                                    placement=placement)
                    show = asyncio.ensure_future(session.show_dialog(dialog))
                    await wait_until(lambda: dialog_rendered(session))
                    opening = dialog._opening
                    assert opening is not None
                    await wait_until(lambda: opening.state is scopes_module.State.AVAILABLE)
                    processor = session.app.key_processor
                    if escape is not None:
                        # Past the first moment of being available, where an
                        # Escape reaching the key processor is one pressed
                        # while it settled, and dropped (on a 15.6 ms clock,
                        # Windows before Python 3.13, the 0.05 s the input
                        # holds it doesn't take it past that).
                        await asyncio.sleep(2 * scopes_module._DIALOG_TTIMEOUTLEN)
                        mark = reads[0]
                        inp.send_text(ESCAPE)  # the user cancels...
                        if escape == "parser":
                            await wait_until(lambda: reads[0] > mark)
                        else:
                            await wait_until(
                                lambda: [press.key for press in processor.key_buffer] == [Keys.Escape]
                            )
                    dialog.set_result("expired")  # ...as the job finishes and the app closes it
                    assert await asyncio.wait_for(show, 2) == "expired"
                    counter = KeyCounter(session)
                    await asyncio.sleep(0.05)
                    mark = counter.count
                    inp.send_text(key)
                    await counter.reaches(mark + 1)
                    await asyncio.sleep(0.1)
                    buffer = session._default_buffer
                    return (line.result() if line.done() else None), buffer.text, buffer.cursor_position
                finally:
                    line.cancel()
                    await asyncio.gather(line, return_exceptions=True)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    @pytest.mark.parametrize("escape", ["parser", "processor"])
    async def test_an_escape_pressed_just_before_the_close_leaves_enter_held(
        self, quiet_time: float, placement: str, escape: str
    ):
        assert await self._closed_by_code(placement, escape, ENTER) == (None, "draft", 5)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_a_letter_after_an_escape_pressed_just_before_the_close_is_typed(
        self, quiet_time: float, placement: str
    ):
        assert await self._closed_by_code(placement, "parser", "b") == (None, "draftb", 6)

    @pytest.mark.parametrize("placement", ["box", "inline"])
    async def test_with_no_escape_enter_right_after_the_close_is_held(self, quiet_time: float, placement: str):
        """Guard (G9): the hold after a dialog the user saw."""
        assert await self._closed_by_code(placement, None, ENTER) == (None, "draft", 5)

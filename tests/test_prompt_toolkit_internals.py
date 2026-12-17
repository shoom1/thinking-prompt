"""The prompt_toolkit internals the package reaches into. prompt_toolkit
isn't capped: a release that renames one fails here first (the weekly CI
job runs the newest). The ANSI parser coroutine has a fallback, the
whole-text parse, which makes the same fragments."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from thinking_prompt import thinking_control


class TestThePrivateNamesAreThere:
    def test_the_ansi_parser_coroutine_and_its_fragments(self):
        """Every "ansi" box and Rich write feeds it (_AnsiStream)."""
        assert thinking_control._incremental_parser()

    def test_a_buttons_text_fragments(self):
        """A dialog button's focus and colors (dialog_box._Button)."""
        from prompt_toolkit.widgets import Button

        assert callable(getattr(Button, "_get_text_fragments", None))

    def test_a_scrollable_panes_scroll_to_a_window(self):
        """A dialog body's scrolling to the cursor (dialog_scroll)."""
        from prompt_toolkit.layout import ScrollablePane

        assert callable(getattr(ScrollablePane, "_make_window_visible", None))


def _streamed(chunks: list[str]) -> list[Any]:
    from thinking_prompt._text import coalesce

    stream = thinking_control._AnsiStream()
    fragments: list[Any] = []
    for chunk in chunks:
        fragments += stream.feed(chunk)
    return coalesce(fragments)


_TEXTS = {
    "colors": "plain \x1b[31mred\x1b[1m bold\x1b[0m back\n",
    "a code cut in two": "a\x1b[3",
    "zero-width": "\x01\x1b]8;;https://x\x1b\\\x02link\x01\x1b]8;;\x1b\\\x02 after",
    "a run, then a \\x01 as text": "\x01a\x02\x01\x01b\x02\x01\x1b[\xb2m\x02",
    "a bad color code": "before \x1b[38;2;300;0;0mx\x1b[0m",
    "true color": "\x1b[38;2;10;20;30mrgb\x1b[48;5;200m bg\x1b[0m",
}


@pytest.mark.parametrize("text", _TEXTS.values(), ids=_TEXTS.keys())
@pytest.mark.parametrize("size", [1, 3, 1000], ids=["a character at a time", "in threes", "whole"])
def test_the_whole_text_parse_makes_the_same_fragments(monkeypatch, text: str, size: int):
    chunks = [text[i:i + size] for i in range(0, len(text), size)]
    incremental = _streamed(chunks)
    monkeypatch.setattr(thinking_control, "_INCREMENTAL", False)
    assert thinking_control._AnsiStream()._parser is None  # the fallback
    assert _streamed(chunks) == incremental


async def test_the_hold_on_a_lone_escape_is_the_ttimeoutlen_of_each_read():
    """The terminal holds a lone Escape (it may start a sequence) until
    Application.flush_input, scheduled app.ttimeoutlen after the read that
    left it held: the attribute is read each time the flush is scheduled.
    A dialog shortens it while it's open (DialogManager.show), on an app
    that's running: the next lone Escape is held that long, and once it's
    put back, the app's own again."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout, Window
    from prompt_toolkit.output import DummyOutput

    loop = asyncio.get_running_loop()
    escaped: list[float] = []
    kb = KeyBindings()
    kb.add("escape")(lambda event: escaped.append(loop.time()))
    with create_pipe_input() as inp:
        app: Application[None] = Application(
            layout=Layout(Window()), key_bindings=kb, input=inp, output=DummyOutput()
        )
        assert app.ttimeoutlen == 0.5
        run = asyncio.ensure_future(app.run_async())
        try:
            async def running() -> None:
                while not app.is_running:
                    await asyncio.sleep(0.01)

            async def escape() -> float:
                """Seconds from a lone Escape sent to its binding run."""
                count = len(escaped)
                sent = loop.time()
                inp.send_text("\x1b")
                while len(escaped) == count:
                    await asyncio.sleep(0.005)
                return escaped[-1] - sent

            await asyncio.wait_for(running(), timeout=2)
            app.ttimeoutlen = 0.05
            assert await asyncio.wait_for(escape(), timeout=1.5) < 0.3
            app.ttimeoutlen = 0.5
            assert await asyncio.wait_for(escape(), timeout=1.5) >= 0.4
        finally:
            if not run.done():
                app.exit()
            await asyncio.wait_for(run, timeout=2)

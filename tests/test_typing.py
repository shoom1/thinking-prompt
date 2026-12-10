"""The type hints say what the code takes: mypy accepts each call the
code takes (lines without a mark) and refuses each it refuses (lines
marked ``# refused``)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_CALLS = '''
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.formatted_text import ANSI, HTML, FormattedText
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

from thinking_prompt import (
    ButtonConfig, ChecklistField, Dialog, SelectField, Spinner, ThinkingPromptSession,
)


class TupleButtons(Dialog):
    def get_buttons(self) -> Sequence[ButtonConfig]:
        return (ButtonConfig("OK", result=True),)


def confirm() -> bool:
    return True


def handled(text: str) -> int:  # a handler that returns something
    return len(text)


async def answered(text: str) -> str:
    return text


async def respond(text: str) -> None:
    pass


typed: Callable[[str], Awaitable[None]] = respond


async def main(session: ThinkingPromptSession) -> None:
    await session.yes_no_dialog("Run?", ANSI("\\x1b[1mls\\x1b[0m"))
    await session.message_dialog("Done", HTML("<b>done</b>"))
    await session.button_dialog("Pick", FormattedText([("bold", "one")]), ["a", "b"])
    await session.choice_dialog("Pick", [("", "one")], ("a", "b"))
    await session.checklist_dialog("Pick", lambda: "one", ["a", "b"], default=("a",))
    ButtonConfig("OK", handler=confirm)
    Dialog(body=(("bold", "x"),))
    buttons: Sequence[ButtonConfig] = Dialog().get_buttons()
    Spinner(("a", "b"))
    SelectField("k", "Level", options=("low", "high"))
    # A list of a str type of its own: list is invariant, so list[str]
    # refused them.
    levels: list[Literal["low", "high"]] = ["low", "high"]
    SelectField("k", "Level", options=levels)
    ChecklistField("k", "Level", options=levels, default=levels[:1])
    await session.choice_dialog("Pick", "one", levels)
    Spinner(levels)
    # The README's key-binding recipe.
    keys = session.app.key_bindings
    assert isinstance(keys, KeyBindings)

    @keys.add("c-r")
    def insert_last_command(event: KeyPressEvent) -> None:
        buffer = event.app.layout.get_buffer_by_name(DEFAULT_BUFFER)
        if buffer is not None:
            buffer.insert_text("git status")

    session.on_input(handled)
    await session.run_async(answered)
    await session.run_async(typed)
    await session.yes_no_dialog("Run?", 5)  # refused
    ButtonConfig("OK", handler=5)  # refused
'''


def test_the_type_hints_take_what_the_code_takes(tmp_path: Path):
    api = pytest.importorskip("mypy.api")
    calls = tmp_path / "calls.py"
    calls.write_text(_CALLS)
    out, _, _ = api.run([str(calls), "--cache-dir", str(tmp_path / "cache"), "--no-error-summary"])
    flagged = {int(line) for line in re.findall(rf"^{re.escape(str(calls))}:(\d+): error", out, re.M)}
    refused = {n for n, line in enumerate(_CALLS.splitlines(), 1) if line.endswith("# refused")}
    assert flagged == refused, out

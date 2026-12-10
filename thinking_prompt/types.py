"""
Type definitions for thinking_prompt: the type aliases and literals the
package's signatures use.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import (
    Literal,
    cast,
)

from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

# =============================================================================
# Type Aliases
# =============================================================================

# Content format for thinking box rendering
ContentFormat = Literal["plain", "ansi"]

# Which end of overflowing thinking-box content stays visible: "tail" keeps
# the newest lines (streaming), "head" the first lines (e.g. a task list).
Overflow = Literal["tail", "head"]

# How a dialog is drawn: "box" floats a framed dialog over the session;
# "inline" draws it as rows between the prompt and the status bar.
Placement = Literal["box", "inline"]


InputWhileBusy = Literal["refuse", "queue"]


def check_choice(name: str, value: object, choices: tuple[str, ...]) -> None:
    """Raise ValueError unless ``value`` is one of ``choices``."""
    if value not in choices:
        listed = " or ".join(repr(choice) for choice in choices)
        raise ValueError(f"{name} must be {listed}, got {value!r}")


def check_count(name: str, value: object, least: int, *, optional: bool = False) -> None:
    """Raise ValueError unless ``value`` is an int (not a bool) of at least
    ``least``, or None when ``optional``. Checked where it's passed, so a
    bad count isn't first met while drawing."""
    if optional and value is None:
        return
    none = " (or None)" if optional else ""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be an int{none}, got {value!r}")
    if value < least:
        raise ValueError(f"{name} must be at least {least}{none}, got {value!r}")


def check_flag(name: str, value: object, *, optional: bool = False) -> None:
    """Raise ValueError unless ``value`` is True or False, or None when
    ``optional``: "no" would pass for true."""
    if isinstance(value, bool) or (optional and value is None):
        return
    none = " (or None)" if optional else ""
    raise ValueError(f"{name} must be True or False{none}, got {value!r}")


def check_text(name: str, value: object, *, optional: bool = False) -> None:
    """Raise ValueError unless ``value`` is a str, or None when
    ``optional``: anything else showed as its repr."""
    if isinstance(value, str) or (optional and value is None):
        return
    none = " (or None)" if optional else ""
    raise ValueError(f"{name} must be a str{none}, got {value!r}")


def check_key(name: str, value: object) -> None:
    """Raise ValueError unless ``value`` names a key prompt_toolkit binds
    ("c-t", "f5", "x")."""
    if isinstance(value, str):
        try:
            KeyBindings().add(value)
            return
        except ValueError:
            pass
    raise ValueError(f'{name} must be a key such as "c-t", got {value!r}')


# The session's own keys: Ctrl+C stops, Ctrl+D exits, Enter submits (Enter
# is Ctrl+M, and Ctrl+J for a terminal that sends a newline for it). Bound
# to something else, they'd stop doing that; <any> would take them all.
_SESSION_KEYS = frozenset({
    Keys.ControlC, Keys.SIGINT, Keys.ControlD, Keys.ControlM, Keys.ControlJ, Keys.Any,
})


def check_expand_key(value: object) -> None:
    """Raise ValueError unless ``value`` names a key prompt_toolkit binds
    that isn't one of the session's own (Ctrl+C, Ctrl+D, Enter)."""
    check_key("expand_key", value)
    bindings = KeyBindings()
    bindings.add(cast(str, value))(lambda event: None)
    if bindings.bindings[0].keys[0] in _SESSION_KEYS:
        raise ValueError(
            f"expand_key can't be {value!r}: Ctrl+C, Ctrl+D and Enter are "
            "the session's own keys (stop, exit, submit)"
        )


def check_input_while_busy(value: object) -> None:
    """Raise ValueError unless ``value`` is 'refuse' or 'queue'."""
    check_choice("input_while_busy", value, ("refuse", "queue"))


def check_placement(value: object, *, name: str = "placement", optional: bool = False) -> None:
    """Raise ValueError unless ``value`` is a Placement (or None, when
    ``optional``), naming it ``name``."""
    if optional and value is None:
        return
    check_choice(name, value, ("box", "inline"))

# Returns a thinking box's current content; the box re-reads it while drawn.
ContentCallback = Callable[[], str]

# Handles one line of submitted input: a function, or an async function
# (the session runs its coroutine as a task that Ctrl+C can cancel). What
# either returns is ignored.
InputHandler = Callable[[str], object]

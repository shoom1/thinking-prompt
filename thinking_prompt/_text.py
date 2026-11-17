"""
Text helpers shared by the thinking box, the transcript, error lines and
dialogs (internal).
"""
from __future__ import annotations

import re
from functools import lru_cache
from itertools import groupby
from typing import NamedTuple

from prompt_toolkit.formatted_text import AnyFormattedText, FormattedText, to_formatted_text
from prompt_toolkit.formatted_text.base import OneStyleAndTextTuple
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth


def coalesce(fragments: list[OneStyleAndTextTuple]) -> list[OneStyleAndTextTuple]:
    """Merge adjacent fragments with identical style; drop empty text.

    ANSI parsing produces ~one fragment per character; coalescing keeps
    memory and repaint cost proportional to styled runs instead. A run's
    text is joined once (added to a fragment at a time, it's copied each
    time).
    """
    out: list[OneStyleAndTextTuple] = []
    # A run of fragments in one style; 3-tuples (mouse handlers) aren't merged.
    for style, run in groupby(
        (frag for frag in fragments if frag[1]),
        lambda frag: frag[0] if len(frag) == 2 else None,
    ):
        if style is None:
            out.extend(run)
        else:
            out.append((style, "".join(frag[1] for frag in run)))
    return out


def format_exception_detail(exc: BaseException) -> str:
    """Format an exception as "Type: message", or just "Type" if message is empty."""
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def cut(text: str, columns: int) -> str:
    """``text`` in at most ``columns`` terminal columns, ending in "…" if cut."""
    if get_cwidth(text) <= columns:
        return text
    if columns < 1:
        return ""
    kept = ""
    for char in text:
        if get_cwidth(kept + char) > columns - 1:
            break
        kept += char
    return kept.rstrip() + "…"


FORMATTED_TEXT = "a str, or formatted text: (style, text) pairs, such as a FormattedText, or HTML or ANSI"


@lru_cache(maxsize=1024)
def _style_problem(style: str) -> str | None:
    """Why prompt_toolkit can't use the fragment style ``style`` (None if it
    can), read as it reads one when it prints it: class names (looked up,
    here in no rules), then colors and attributes. Cached: a callable's
    text is checked at every draw."""
    try:
        Style([]).get_attrs_for_style_str(style)
    except (ValueError, AssertionError) as exc:
        return str(exc)
    return None


def checked_fragments(content: object, takes: str) -> FormattedText:
    """``content``, formatted text, as a FormattedText; anything else raises
    ValueError, its message led by ``takes`` ("add_response() takes").
    Checked before anything keeps it: a bad fragment kept in the transcript,
    or in a dialog, fails every redraw after it."""
    if hasattr(content, "__pt_formatted_text__") and not isinstance(content, list):
        content = to_formatted_text(content)
    if isinstance(content, (list, tuple)):
        for fragment in content:
            if not (
                isinstance(fragment, tuple)
                and len(fragment) in (2, 3)
                and isinstance(fragment[0], str)
                and isinstance(fragment[1], str)
            ):
                raise ValueError(f"{takes} {FORMATTED_TEXT}; got the fragment {fragment!r}")
            problem = _style_problem(fragment[0])
            if problem is not None:
                raise ValueError(
                    f"{takes} {FORMATTED_TEXT}; the fragment {fragment!r} has a "
                    f"style prompt_toolkit can't use: {problem}"
                )
        return FormattedText(content)
    raise ValueError(f"{takes} {FORMATTED_TEXT}; got {content!r}")


# How deep callables returning callables are called for their text.
_CALLABLES_DEEP = 100


def drawn_text(result: object, takes: str) -> AnyFormattedText:
    """What a callable returned (a status, a prompt, a dialog body), as text
    to draw: a str or None as it is; anything else read as prompt_toolkit
    reads formatted text, a callable it returns called in turn
    (merge_formatted_text() returns one), and checked. ValueError, led by
    ``takes``, when it isn't text; whatever the callables raise, raised."""
    for _ in range(_CALLABLES_DEEP):
        if not callable(result):
            break
        result = result()
    if callable(result):
        # One that always returns one (a Mock, one returning itself) would
        # be called forever.
        raise ValueError(f"{takes} {FORMATTED_TEXT}; got callables over {_CALLABLES_DEEP} deep")
    if result is None or isinstance(result, str):
        return result
    if isinstance(result, tuple):
        result = list(result)
    try:
        fragments = to_formatted_text(result)  # type: ignore[arg-type]
    except ValueError:
        raise ValueError(f"{takes} {FORMATTED_TEXT}; got {result!r}") from None
    return checked_fragments(fragments, takes)


def styled_lines(style: str, text: str) -> list[OneStyleAndTextTuple]:
    """``text`` in ``style``, its newlines unstyled: a newline written with
    a background color set makes the terminal fill the next line with it
    (a full-width bar after the line)."""
    fragments: list[OneStyleAndTextTuple] = []
    for i, piece in enumerate(text.split("\n")):
        if i:
            fragments.append(("", "\n"))
        if piece:
            fragments.append((style, piece))
    return fragments


# What prompt_toolkit's ANSI parser reads as one: zero-width text (\x01 up
# to \x02), written as it is; an escape (ESC and the character after it:
# with "[", a control sequence, else the parser drops both); U+009B, a
# control sequence.
_SPECIAL = re.compile(r"[\x01\x1b\x9b]")
# A control sequence's parameters as the parser reads them, ASCII digits
# and ";" (it reads any digit, "²" too, then fails in int()); and as the
# grammar has them, with "?" and ":", and the bytes before its final one.
_PARAMETERS = re.compile(r"[0-9;]*")
_ANY_PARAMETERS = re.compile(r"[\x20-\x3f]*")
# A sequence longer than this, cut short at the text's end, is none: it's
# dropped, so a box doesn't hold it, and read it again, piece by piece.
_LONGEST_CUT = 256
# Zero-width text the text's end leaves open is held as a sequence cut
# short is (the parser shows it only once it's closed); past this long,
# it's passed on.
_LONGEST_ZERO_WIDTH = 4096


def _parameters_end(text: str, start: int, pattern: re.Pattern[str]) -> int:
    """Where the parameters starting at ``start`` end: ``pattern``, and any
    digit that isn't ASCII (the parser reads it as a digit)."""
    def run_end(pos: int) -> int:
        match = pattern.match(text, pos)
        return match.end() if match else pos

    end = run_end(start)
    while end < len(text) and not text[end].isascii() and text[end].isdigit():
        end = run_end(end + 1)
    return end


def _capped(parameters: str, cap: int) -> str:
    """``parameters`` (ASCII digits and ";") with each number at most
    ``cap`` and written without its leading zeros: the parser int()s every
    number of a sequence, and int() refuses a string of more than 4,300
    digits."""
    def number(n: str) -> str:
        digits = n.lstrip("0")
        if len(digits) > len(str(cap)):
            return str(cap)
        return str(min(int(digits), cap)) if digits else n[:1]

    return ";".join(number(n) for n in parameters.split(";"))


def _color_code(parameters: str) -> str:
    """A color code with ``parameters`` (ASCII digits and ";"), each number
    at most 255: one over makes a color ("#12c0000") that raises at print."""
    return f"\x1b[{_capped(parameters, 255)}m"


# Where prompt_toolkit's parser is when a text ends: outside zero-width
# text, just after a run (it reads a \x01 next as text), or inside a run
# passed on before it closed (what comes next is the run's, up to \x02).
OUTSIDE, AFTER_RUN, IN_RUN = "outside", "after a run", "in a run"


class Fixed(NamedTuple):
    """fixed_sequences()'s result: the text made safe, what it cuts short
    at its end, and where the parser is once it has read the text."""

    text: str
    cut: str
    state: str


def fixed_sequences(text: str, *, colors_only: bool = False, state: str = OUTSIDE) -> Fixed:
    """``text`` read as prompt_toolkit's ANSI parser reads it, each control
    sequence made safe for the parser; what the text cuts short at its end
    (a sequence, ESC alone, zero-width text not yet closed), which the next
    text goes on; and where the parser is then, for the next text's
    ``state`` (the parser at the start of this one).

    The parser raised on a digit that isn't ASCII (int("²")), so a
    sequence with one is dropped; a color code's numbers are at most 255,
    another sequence's at most 9,999, each written without its leading
    zeros (int() refuses more than 4,300 digits).
    An escape that isn't a sequence (ESC and the character after it) is
    kept, for the parser to drop; zero-width text is kept as it is (a
    \x01 right after a run is text to the parser, and so it is here).
    ``colors_only``: only color codes are kept, every other sequence (a
    cursor move; one the grammar allows but the parser doesn't read, "?25l"
    too) and escape is dropped."""
    pieces: list[str] = []
    pos = 0
    if state == IN_RUN:
        close = text.find("\x02")
        if close < 0:
            return Fixed(text, "", IN_RUN)
        pos = close + 1
        pieces.append(text[:pos])
    after_run = state != OUTSIDE
    while (found := _SPECIAL.search(text, pos)) is not None:
        start = found.start()
        if start > pos:
            pieces.append(text[pos:start])
            after_run = False
        char = text[start]
        if char == "\x01":
            if after_run:
                # The parser reads the character after a run itself,
                # checking it only for an escape: a \x01 it reads next (a
                # sequence dropped between them, too) is text, and what
                # follows it is parsed, so it's read on here.
                pieces.append("\x01")
                pos, after_run = start + 1, False
                continue
            close = text.find("\x02", start)
            if close < 0:
                if len(text) - start <= _LONGEST_ZERO_WIDTH:
                    return Fixed("".join(pieces), text[start:], OUTSIDE)
                # Passed on open: the parser is inside the run.
                pieces.append(text[start:])
                return Fixed("".join(pieces), "", IN_RUN)
            pos = close + 1
            pieces.append(text[start:pos])
            after_run = True
            continue
        if char == "\x1b":
            if start + 1 == len(text):
                return Fixed("".join(pieces), text[start:], AFTER_RUN if after_run else OUTSIDE)
            if text[start + 1] != "[":
                pos = start + 2
                if not colors_only:
                    pieces.append(text[start:pos])
                    after_run = False
                continue
        begin = start + (1 if char == "\x9b" else 2)
        end = _parameters_end(text, begin, _ANY_PARAMETERS if colors_only else _PARAMETERS)
        if end == len(text):
            cut = text[start:]
            return Fixed(
                "".join(pieces), cut if len(cut) <= _LONGEST_CUT else "", AFTER_RUN if after_run else OUTSIDE
            )
        parameters, final, pos = text[begin:end], text[end], end + 1
        if final == "m" and _PARAMETERS.fullmatch(parameters):
            pieces.append(_color_code(parameters))
            after_run = False
        elif not colors_only and parameters.replace(";", "").isascii():
            # At most 9,999, as the parser caps it.
            pieces.append(text[start:begin] + _capped(parameters, 9999) + final)
            after_run = False
    if pos < len(text):
        pieces.append(text[pos:])
        after_run = False
    return Fixed("".join(pieces), "", AFTER_RUN if after_run else OUTSIDE)

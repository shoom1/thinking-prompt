"""
Thinking box control: draws one box's text (a FormattedTextControl).
"""
from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from functools import lru_cache

from prompt_toolkit.formatted_text import (
    ANSI,
    FormattedText,
    StyleAndTextTuples,
    fragment_list_to_text,
    to_formatted_text,
)
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.output.vt100 import BG_ANSI_COLORS, FG_ANSI_COLORS

from ._text import OUTSIDE, coalesce, fixed_sequences
from .types import ContentCallback, ContentFormat, Overflow

logger = logging.getLogger(__name__)

# Width assumed when formatting before the first render (size unknown).
_DEFAULT_WIDTH = 80


@lru_cache(maxsize=4096)
def _char_width(char: str) -> int:
    """Columns the window draws ``char`` in (a tab, drawn as ^I, takes 2)."""
    return Char(char).width


def _wrap(line: StyleAndTextTuples, width: int) -> list[StyleAndTextTuples]:
    """``line`` cut into the rows it takes at ``width`` columns, as the
    window wraps it (see _Rows)."""
    rows = _Rows(width)
    rows.extend(line)
    return rows.cut(line, 0, len(rows))


class _Rows:
    """Where each row of a line starts at ``width`` columns, as the window
    wraps it: a character wider than what's left of a row starts the next
    one, even at the start of a row (one wider than the window leaves an
    empty row before it). Zero or fewer columns: one row.

    The line may grow at its end, by fragments added or by text added to
    its last fragment: extend() wraps only what's new. A row is cut out of
    the line only when it's drawn (cut()).
    """

    def __init__(self, width: int) -> None:
        self.width = width
        # Where each row starts: (fragment, offset in its text).
        self.starts: list[tuple[int, int]] = [(0, 0)]
        self._used = 0  # columns the last row takes
        self._at = (0, 0)  # where the line is wrapped up to

    def __len__(self) -> int:
        return len(self.starts)

    def extend(self, line: StyleAndTextTuples) -> None:
        """Wrap what ``line`` has gained since the last call."""
        width = self.width
        if width <= 0 or not line:
            return
        starts, used = self.starts, self._used
        k, offset = self._at
        while k < len(line):
            style, text = line[k][0], line[k][1]
            if "[ZeroWidthEscape]" not in style:
                new = text[offset:] if offset else text
                if new.isascii() and new.isprintable():  # a column a character
                    i, end = offset, len(text)
                    while i < end:
                        if used >= width:
                            starts.append((k, i))
                            used = 0
                        take = min(width - used, end - i)
                        i += take
                        used += take
                else:
                    for i in range(offset, len(text)):
                        char_width = _char_width(text[i])
                        if used + char_width > width:
                            starts.append((k, i))
                            used = 0
                        used += char_width
            k, offset = k + 1, 0
        self._used = used
        # The last fragment may grow: go on from its end.
        self._at = (len(line) - 1, len(line[-1][1]))

    def cut(self, line: StyleAndTextTuples, first: int, last: int) -> list[StyleAndTextTuples]:
        """Rows ``first`` up to ``last`` of ``line``, as fragments."""
        starts = self.starts
        rows: list[StyleAndTextTuples] = []
        for r in range(first, last):
            k0, i0 = starts[r]
            k1, i1 = starts[r + 1] if r + 1 < len(starts) else (len(line), 0)
            row: StyleAndTextTuples = []
            for k in range(k0, min(k1 + 1, len(line))):
                style, text = line[k][0], line[k][1]
                if "[ZeroWidthEscape]" in style:
                    # In the row it comes in: no row starts at one.
                    if k < k1:
                        row.append((style, text))
                    continue
                piece = text[i0 if k == k0 else 0 : i1 if k == k1 else len(text)]
                if piece:
                    row.append((style, piece))
            rows.append(row)
        return rows


def _incremental_parser() -> bool:
    """Whether prompt_toolkit's ANSI has the parser coroutine _AnsiStream
    feeds, and the list it makes fragments in (private names, the same
    from 3.0.36 on)."""
    ansi = ANSI("")
    return callable(getattr(ansi, "_parse_corot", None)) and isinstance(
        getattr(ansi, "_formatted_text", None), list
    )


# Without them (a prompt_toolkit release that renamed them), an "ansi"
# box's whole text is parsed again at each write: slower, and the same.
_INCREMENTAL = _incremental_parser()


class _AnsiStream:
    """ANSI text parsed as it comes: feed() parses only the text it's given,
    going on from where the text before left the parser (the style in
    force, an escape cut in two).

    It feeds prompt_toolkit's own parser, the coroutine ANSI() feeds a
    character at a time (ANSI._parse_corot, the same from 3.0.36 on), and
    takes the fragments it makes as it goes. Each control sequence is made
    safe for it first (see fixed_sequences): a sequence cut short waits
    for the text that ends it. Without that coroutine (_INCREMENTAL), it
    parses the whole text so far with ANSI() and takes the fragments past
    the ones it took before.
    """

    def __init__(self) -> None:
        self._ansi = ANSI("")
        self._parser = self._ansi._parse_corot() if _INCREMENTAL else None
        if self._parser is not None:
            self._parser.send(None)  # type: ignore[arg-type]
        self._text = ""  # the text so far, for the whole-text parse
        self._taken = 0  # the fragments of it already returned
        self._cut = ""  # a control sequence the text so far cut short
        # Where the parser is after the text so far (see fixed_sequences).
        self._state = OUTSIDE

    def feed(self, text: str) -> StyleAndTextTuples:
        """Parse ``text``: the fragments it makes, a character each."""
        fixed = fixed_sequences(self._cut + text, state=self._state)
        self._cut, self._state = fixed.cut, fixed.state
        if self._parser is None:
            self._text += fixed.text
            whole = to_formatted_text(ANSI(self._text))
            fragments = list(whole[self._taken:])
            self._taken = len(whole)
            return fragments
        send = self._parser.send
        for char in fixed.text:
            send(char)
        made = self._ansi._formatted_text
        fragments = list(made)
        made.clear()  # the parser appends to this very list
        return fragments


# An escape other than a color code. One can swallow the newline after it
# (e.g. "\x1b\n", or zero-width text "\x01...\x02"), so in ANSI text after
# one, a line can't be found by its newline.
_OTHER_ESCAPE_RE = re.compile(r"\x1b(?!\[[0-9;]*m)|[\x01\x9b]")

# Widths whose rows are kept. A box's height is counted at the terminal's
# width and it's drawn at its window's: one width, unless the window is
# narrower (or the terminal was resized).
_WIDTHS_KEPT = 4


# The color code parameters that set the styles an ANSI parse names, colors
# aside.
_ATTRIBUTE_CODES = {
    "bold": "1", "dim": "2", "italic": "3", "underline": "4",
    "blink": "5", "reverse": "7", "hidden": "8", "strike": "9",
}
_HEX_COLOR_RE = re.compile(r"#[0-9a-f]{6}")


def _code_for(style: str) -> str | None:
    """A color code that sets ``style``, a style an ANSI parse makes
    ("ansigreen bg:#102030 bold"), where no style is in force; None when
    no code does (a true color over 255 made "#12c0000", before a box's
    codes were made safe: see fixed_sequences)."""
    params = []
    for name in style.split():
        background = name.startswith("bg:")
        color = name[3:] if background else name
        names = BG_ANSI_COLORS if background else FG_ANSI_COLORS
        if name in _ATTRIBUTE_CODES:
            params.append(_ATTRIBUTE_CODES[name])
        elif color in names:
            params.append(str(names[color]))
        elif _HEX_COLOR_RE.fullmatch(color):
            rgb = ";".join(str(int(color[i:i + 2], 16)) for i in (1, 3, 5))
            params.append(f"{48 if background else 38};2;{rgb}")
        else:
            return None
    return f"\x1b[{';'.join(params)}m" if params else ""


def _blank(line: StyleAndTextTuples) -> bool:
    """True if ``line`` shows nothing but whitespace."""
    return not fragment_list_to_text(line).strip()


def _row_count(line: StyleAndTextTuples, width: int) -> int:
    rows = _Rows(width)
    rows.extend(line)
    return len(rows)


# A line growing by small appends keeps a fragment for each; merged while
# its last fragment is shorter than this, so merging copies little.
_MERGE_LIMIT = 4096


def _add_fragments(line: StyleAndTextTuples, fragments: StyleAndTextTuples) -> None:
    """Add ``fragments`` to the end of ``line``, the first one merged into
    line's last one if they share a style and that one is short."""
    for fragment in fragments:
        if (
            line
            and len(fragment) == 2
            and len(line[-1]) == 2
            and line[-1][0] == fragment[0]
            and len(line[-1][1]) < _MERGE_LIMIT
        ):
            line[-1] = (fragment[0], line[-1][1] + fragment[1])
        else:
            line.append(fragment)


class _ParsedLines:
    """The lines a box's text shows, parsed once per text.

    Streamed text grows at its end: what's added is parsed on its own,
    going on from where the text before left the parse (the style in force,
    an escape cut in two), and the rows of the line it lengthens are
    counted on from where they were. A text that starts as the last one
    did, up to its last line (an edit of that line), is parsed from that
    line on: the lines before it are kept, and ANSI text is parsed after a
    code that sets the style in force there. Any other text is parsed
    whole, as is such an edit of ANSI text after an escape other than a
    color code or in a style no code sets. A line's rows are counted once
    for each width.
    """

    def __init__(self, style: str) -> None:
        self._style = style  # plain text's
        self._format: ContentFormat | None = None
        self._text = ""
        self._lines: list[StyleAndTextTuples] = []
        self._blank: list[bool] = []  # each line's _blank()
        self._rows: dict[int, list[int]] = {}  # width -> each line's rows
        self._last_rows: dict[int, _Rows] = {}  # width -> the last line's, to go on
        # The rows of the line before the last one last cut from (_fit).
        self._cut_rows: tuple[tuple[int, int], _Rows] | None = None
        self._shown = 0  # lines but the trailing blank ones
        # Where the last line starts, whether the lines before it can be
        # kept, and a code that sets the style in force there (ANSI).
        self._last_start = 0
        self._keepable = True
        self._style_code = ""
        # ANSI text: the parse, gone as far as the text does.
        self._stream: _AnsiStream | None = None

    def update(self, text: str, content_format: ContentFormat) -> None:
        """Parse ``text``: what's added, or from the last line on, when it
        can."""
        if content_format == self._format and text == self._text:
            return
        if content_format == self._format and self._lines and text.startswith(self._text):
            self._add(text)
            return
        start = self._last_start
        if not (
            content_format == self._format
            and self._keepable
            and text.startswith(self._text[:start])
        ):
            self._format = content_format
            self._lines.clear()
            self._blank.clear()
            self._rows.clear()
            self._last_rows.clear()
            self._keepable = True
            self._style_code = ""
            start = 0
        self._parse_from(text, start)

    def _add(self, text: str) -> None:
        """Parse what ``text`` adds to the last text."""
        added = text[len(self._text):]
        last_start = text.rfind("\n") + 1
        if self._format == "ansi":
            assert self._stream is not None
            fragments = self._stream.feed(added)
            pieces = [coalesce(piece) for piece in split_lines(fragments)]
            if self._keepable and last_start > self._last_start:
                self._keep_style(text, self._last_start, last_start, fragments)
        else:
            pieces = [[(self._style, piece)] if piece else [] for piece in added.split("\n")]
        last = self._lines[-1]
        _add_fragments(last, pieces[0])
        self._blank[-1] = self._blank[-1] and _blank(pieces[0])
        new = pieces[1:]
        for width, rows in self._rows.items():
            last_rows = self._last_rows[width]
            last_rows.extend(last)
            rows[-1] = len(last_rows)
            if new:
                rows.extend(_row_count(line, width) for line in new[:-1])
                last_rows = self._last_rows[width] = _Rows(width)
                last_rows.extend(new[-1])
                rows.append(len(last_rows))
        self._lines.extend(new)
        self._blank.extend(_blank(line) for line in new)
        self._text = text
        self._last_start = last_start
        self._find_shown()

    def _keep_style(
        self, text: str, start: int, last_start: int, fragments: StyleAndTextTuples
    ) -> None:
        """Keep a code that sets the style in force where the last line
        starts (``last_start``): its newline's, the last in ``fragments``,
        unless an escape other than a color code came after ``start``."""
        code = None
        if not _OTHER_ESCAPE_RE.search(text, start, last_start):
            newline = next(f for f in reversed(fragments) if f[1] == "\n")
            code = _code_for(newline[0])
        if code is None:
            self._keepable = False
        else:
            self._style_code = code

    def _parse_from(self, text: str, start: int) -> None:
        """Parse ``text`` from ``start``, where the last line starts."""
        keep = max(len(self._lines) - 1, 0)
        tail = text[start:]
        last_start = text.rfind("\n") + 1
        new: list[StyleAndTextTuples]
        if self._format == "ansi":
            self._stream = _AnsiStream()
            fragments = self._stream.feed(self._style_code + tail)
            new = [coalesce(line) for line in split_lines(fragments)]
            if self._keepable and last_start > start:
                self._keep_style(text, start, last_start, fragments)
        else:
            self._stream = None
            new = [[(self._style, line)] for line in tail.split("\n")]
        del self._lines[keep:]
        self._lines.extend(new)
        del self._blank[keep:]
        self._blank.extend(_blank(line) for line in new)
        self._cut_rows = None
        for width, rows in self._rows.items():
            del rows[keep:]
            rows.extend(_row_count(line, width) for line in new[:-1])
            last_rows = self._last_rows[width] = _Rows(width)
            last_rows.extend(new[-1])
            rows.append(len(last_rows))
        self._text = text
        self._last_start = last_start
        self._find_shown()

    def _find_shown(self) -> None:
        # Trailing blank lines aren't content (a trailing newline ends the
        # last line).
        shown = len(self._lines)
        while shown > 1 and self._blank[shown - 1]:
            shown -= 1
        self._shown = shown

    @property
    def lines(self) -> list[StyleAndTextTuples]:
        """The lines shown, as fragments."""
        return self._lines[: self._shown]

    def rows(self, width: int) -> list[int]:
        """The rows each line shown takes at ``width`` columns."""
        rows = self._rows.get(width)
        if rows is None:
            if len(self._rows) == _WIDTHS_KEPT:
                oldest = next(iter(self._rows))
                del self._rows[oldest]
                self._last_rows.pop(oldest, None)
            rows = self._rows[width] = [_row_count(line, width) for line in self._lines[:-1]]
            if self._lines:
                last_rows = self._last_rows[width] = _Rows(width)
                last_rows.extend(self._lines[-1])
                rows.append(len(last_rows))
        return rows[: self._shown]

    def wrapped(self, index: int, width: int) -> _Rows:
        """The rows of line ``index`` at ``width`` columns, to cut rows from."""
        if index == len(self._lines) - 1:
            self.rows(width)
            return self._last_rows[width]
        key = (index, width)
        if self._cut_rows is None or self._cut_rows[0] != key:
            rows = _Rows(width)
            rows.extend(self._lines[index])
            self._cut_rows = (key, rows)
        return self._cut_rows[1]


def _format_key_for_display(key: str) -> str:
    """
    Format a prompt_toolkit key binding for display.

    Converts key binding syntax to human-readable format.
    Examples: "c-t" → "ctrl-t", "c-e" → "ctrl-e", "escape" → "escape"

    Args:
        key: Key binding in prompt_toolkit format.

    Returns:
        Human-readable key representation.
    """
    if key.startswith("c-"):
        return f"ctrl-{key[2:]}"
    return key


class ThinkingBoxControl(FormattedTextControl):
    """
    Draws one thinking box's text.

    It reads the text from ``get_text`` each time it's drawn, parses what
    changed since (streamed text: from its last line on), and fits it
    to the rows it gets: when it overflows, one end is kept (``overflow``:
    "tail" = newest lines, "head" = first lines) and a hint names the
    hidden lines. Collapsed, the rows are capped at ``max_collapsed_lines``;
    expanded, only by the window's height.

    Whether the box is expanded isn't its own state: it reads the
    ``expanded`` predicate it's given (ThinkingBoxManager passes the one
    mode all its boxes share). The box's life (its content, finishing it)
    is ThinkingBox's; the control only draws.

    Example:
        expanded = False
        chunks: list[str] = []
        control = ThinkingBoxControl(
            lambda: "".join(chunks), max_collapsed_lines=10, expanded=lambda: expanded
        )
        Window(content=control, ...)

        chunks.append("Processing...\\n")
        # Shown at the next redraw: the control reads its text when drawn.
        # on_draw= can ask for that redraw (ThinkingBoxManager's does).

        expanded = True  # e.g. the user pressed Ctrl+T
    """

    def __init__(
        self,
        get_text: ContentCallback,
        *,
        max_collapsed_lines: int = 15,
        style: str = "class:thinking-box",
        expand_key: str = "c-t",
        overflow: Overflow = "tail",
        content_format: ContentFormat = "plain",
        expanded: Callable[[], bool] | None = None,
        on_draw: Callable[[], None] | None = None,
    ) -> None:
        """
        Initialize the thinking box control.

        Args:
            get_text: Returns the text to draw; read on every draw. If it
                raises, the box draws nothing (logged once).
            max_collapsed_lines: Max lines when collapsed (0: none).
            style: Style class for the content.
            expand_key: Key binding for expand/collapse (prompt_toolkit format).
            overflow: Which end of overflowing content stays visible:
                "tail" (newest lines, default) or "head" (first lines).
            content_format: "plain" or "ansi" (set_content_format() changes it).
            expanded: Whether the box is expanded right now (default:
                never). ThinkingBoxManager passes its shared mode.
            on_draw: Called each time the box is drawn. A box fed by a
                content callback uses it to be redrawn again shortly:
                nothing tells it when the callback's content changes.
        """
        self._get_text = get_text
        self._max_collapsed_lines = max_collapsed_lines
        self._box_style = style
        self._expand_key = expand_key
        self._overflow: Overflow = overflow
        # Width of the last render, for wrap-aware checks made between
        # renders (e.g. whether the expand key applies).
        self._last_width = _DEFAULT_WIDTH
        self._expanded = expanded or (lambda: False)
        self._on_draw = on_draw
        self._content_format: ContentFormat = content_format
        # A raising get_text is logged once, not on every redraw.
        self._callback_failed = False
        # The text a frame reads, read once (see hold_text): None outside a
        # frame, and in one until it's first read.
        self._in_frame = False
        self._frame_text: str | None = None
        self._parsed = _ParsedLines(style)
        self._lock = threading.RLock()

        # Pass our formatting function to parent
        super().__init__(
            text=self._get_formatted_text,
            style=style,
            focusable=False,
            show_cursor=False,
        )

    @property
    def content_format(self) -> ContentFormat:
        """Get the current content format."""
        with self._lock:
            return self._content_format

    def set_content_format(self, fmt: ContentFormat) -> None:
        """Set the content format (e.g. to switch to ANSI mode dynamically)."""
        with self._lock:
            self._content_format = fmt

    def _get_formatted_text(self) -> FormattedText:
        """
        Get content as FormattedText, fitted as if rendered at the last
        known width with no height limit beyond the collapsed cap.

        Rendering goes through create_content(), which knows the real size;
        this is FormattedTextControl's text callable (and a test hook).
        """
        return self._format(self._last_width, None)

    def create_content(self, width: int, height: int | None) -> UIContent:
        """Render content fitted to the window's actual width and height.

        Bypasses FormattedTextControl's per-render text cache: the fit
        depends on the size, which its text callable can't see.
        """
        self._last_width = width
        if self._on_draw is not None:
            self._on_draw()
        fragments = to_formatted_text(self._format(width, height), style=self.style)
        lines = [list(line) for line in split_lines(fragments)]
        return UIContent(
            get_line=lambda i: lines[i], line_count=len(lines), show_cursor=False
        )

    def _format(self, width: int, height: int | None) -> FormattedText:
        """Fit the current content into ``height`` rows of ``width`` columns."""
        content = self.content
        if not content:
            return FormattedText([])

        with self._lock:
            if self.is_expanded:
                limit = height
            elif height is None:
                limit = self._max_collapsed_lines
            else:
                limit = min(height, self._max_collapsed_lines)
            return self._fit(self._parse(content), width, limit)

    def _parse(self, content: str) -> _ParsedLines:
        """The content's lines, parsed only as far as the text changed.

        ANSI content is parsed in order, so a style opened on an earlier
        line still applies to later lines even when the earlier ones are
        cut off.
        """
        self._parsed.update(content, self._content_format)
        return self._parsed

    def _fit(self, parsed: _ParsedLines, width: int, limit: int | None) -> FormattedText:
        """Keep the rows of ``parsed`` that fit in ``limit`` rows (None = no
        limit) at ``width`` columns.

        On overflow the hint takes the rows it wraps to and the rest go to
        the rows at the ``overflow`` end: whole lines, then as many rows of
        the next line as fit (its end in tail mode, its start in head mode).
        A line cut so is hidden in part, and the hint counts it. With no row
        left for content beside the hint, the box shows content only.
        """
        lines, rows = parsed.lines, parsed.rows(width)
        if limit is None or sum(rows) <= limit:
            return self._join(lines)

        # The hint's rows, counted at its longest (every line hidden): the
        # count it names can't make it wrap onto a row it wasn't given.
        hint_rows = len(_wrap([("", self._hint(len(lines)))], width))
        show_hint = hint_rows < limit
        body, whole, _ = self._keep(parsed, width, limit - hint_rows if show_hint else limit)
        if not show_hint:
            return self._join(body)

        hint: StyleAndTextTuples = [
            ("class:thinking-box.hint", self._hint(len(lines) - whole))
        ]
        return self._join([hint, *body] if self._overflow == "tail" else [*body, hint])

    def _keep(
        self, parsed: _ParsedLines, width: int, room: int
    ) -> tuple[list[StyleAndTextTuples], int, int]:
        """What of ``parsed`` fits in ``room`` rows of ``width`` columns at
        the ``overflow`` end: whole lines, then as many rows of the next
        line as fit (its end in tail mode, its start in head mode).

        Returns:
            The lines kept, in order, the rows of a cut line each a line of
            its own; how many are whole lines; and how many are a cut
            line's rows (0: no line is cut).
        """
        lines, rows = parsed.lines, parsed.rows(width)
        tail = self._overflow == "tail"
        order = range(len(lines) - 1, -1, -1) if tail else range(len(lines))
        body: list[StyleAndTextTuples] = []  # from the overflow end
        whole = cut = 0
        for i in order:
            if rows[i] <= room:
                body.append(lines[i])
                whole += 1
                room -= rows[i]
                continue
            if room:
                # Only the rows kept are cut out of the line.
                wrapped = parsed.wrapped(i, width)
                if tail:
                    body.extend(reversed(wrapped.cut(lines[i], len(wrapped) - room, len(wrapped))))
                else:
                    body.extend(wrapped.cut(lines[i], 0, room))
                cut = room
            break
        if tail:
            body.reverse()
        return body, whole, cut

    def echo_lines(self, text: str, width: int) -> list[StyleAndTextTuples]:
        """What a finished box echoes of ``text``: its lines as the box
        fits them collapsed at ``width`` columns, with a "..." line where
        they're cut, in place of the hint (its rows go to the text). A line
        cut to some of its rows is one line again. Nothing for blank text.
        """
        if not text.strip():
            return []
        with self._lock:
            parsed = self._parse(text)
            limit = self._max_collapsed_lines
            if sum(parsed.rows(width)) <= limit:
                return parsed.lines
            body, _, cut = self._keep(parsed, width, limit)
            tail = self._overflow == "tail"
            if cut:
                rows = body[:cut] if tail else body[-cut:]
                line = [fragment for row in rows for fragment in row]
                body = [line, *body[cut:]] if tail else [*body[:-cut], line]
            marker: StyleAndTextTuples = [("", "...")]
            return [marker, *body] if tail else [*body, marker]

    def _hint(self, hidden: int) -> str:
        """The line naming how many lines are hidden, and the toggle key."""
        noun = "line" if hidden == 1 else "lines"
        earlier = "earlier " if self._overflow == "tail" else ""
        action = "collapse" if self.is_expanded else "expand"
        key = _format_key_for_display(self._expand_key)
        return f"+{hidden} {earlier}{noun}... {key} to {action}"

    @staticmethod
    def _join(lines: list[StyleAndTextTuples]) -> FormattedText:
        """Join fragment lines with newlines."""
        out: StyleAndTextTuples = []
        for i, line in enumerate(lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return FormattedText(out)

    def hold_text(self, held: bool) -> None:
        """While a frame is drawn (held), the text is read once, at its
        first use: the frame's height, rows and lines come from one text.
        Read at each use, text a thread wrote faster than it's parsed was
        found longer each time, and the frame didn't end while it wrote.
        Outside a frame, each read reads it again."""
        self._in_frame = held
        self._frame_text = None

    @property
    def content(self) -> str:
        """The text to draw ("" if get_text raises or returns something
        that isn't a str; logged once per box). Within a frame, the one
        read at its start (see hold_text)."""
        if not self._in_frame:
            return self._read_text()
        if self._frame_text is None:
            self._frame_text = self._read_text()
        return self._frame_text

    def _read_text(self) -> str:
        """get_text(), checked."""
        try:
            text = self._get_text()
            if not isinstance(text, str):
                raise TypeError(f"a content callback must return a str, got {text!r}")
            return text
        except Exception:
            if not self._callback_failed:
                self._callback_failed = True
                logger.exception("Error in content callback")
            return ""

    @property
    def is_expanded(self) -> bool:
        """Whether the box is expanded (read from its ``expanded`` predicate)."""
        return self._expanded()

    @property
    def max_collapsed_lines(self) -> int:
        """Get max lines for collapsed state."""
        return self._max_collapsed_lines

    @property
    def overflow(self) -> Overflow:
        """Which end of overflowing content stays visible."""
        return self._overflow

    @property
    def can_toggle_expanded(self) -> bool:
        """
        Check if expand toggle should be available.

        Returns True when:
        - Already expanded (can collapse), OR
        - Content overflows the collapsed rows (hint is visible)
        """
        with self._lock:
            if self.is_expanded:
                return True

            return self.get_line_count(self._last_width) > self._max_collapsed_lines

    def get_line_count(self, width: int = _DEFAULT_WIDTH) -> int:
        """
        Count display rows of the content, wrapped at ``width`` columns.

        Args:
            width: Terminal width for wrapping calculation.

        Returns:
            Number of display rows (0 when there is no content).
        """
        content = self.content
        if not content:
            return 0

        with self._lock:
            return sum(self._parse(content).rows(width))

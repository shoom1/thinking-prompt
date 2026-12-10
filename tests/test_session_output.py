"""The session's output methods: what each one prints to the console and
keeps in the transcript."""
from __future__ import annotations

import io
import re
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import (
    ANSI,
    HTML,
    FormattedText,
    fragment_list_to_text,
    to_formatted_text,
)
from prompt_toolkit.output.vt100 import Vt100_Output

from tests.helpers import echoed, keep_console
from tests.test_end_to_end import _ShortOutput
from thinking_prompt import ThinkingPromptSession


def _session(**kwargs: Any) -> ThinkingPromptSession:
    """A session that keeps its console output (echoed() reads it)."""
    session = ThinkingPromptSession(**kwargs)
    keep_console(session._display)
    return session


def _entries(session: ThinkingPromptSession) -> list[Any]:
    return session._display.transcript.iter_entries()


class TestStyledLines:
    """Each of these prints its text in its own style, and the transcript
    keeps that text and style."""

    @pytest.mark.parametrize(
        "method, args, style, text",
        [
            ("add_response", ("x",), "class:transcript.assistant-message", "x\n"),
            ("add_success", ("x",), "class:transcript.success", "[OK] x\n"),
            ("add_warning", ("x",), "class:transcript.warning", "[WARN] x\n"),
            ("add_error", ("x",), "class:transcript.error", "[ERROR] x\n"),
            ("add_system", ("x",), "class:transcript.system", "x\n"),
        ],
        ids=[
            "add_response",
            "add_success",
            "add_warning",
            "add_error",
            "add_system",
        ],
    )
    def test_prints_and_keeps_its_text_in_its_style(self, method, args, style, text):
        session = _session()
        getattr(session, method)(*args)

        (entry,) = _entries(session)
        assert (entry.kind, entry.style, entry.text) == ("styled", style, text)
        (printed,) = session._display.kept
        # The newline unstyled: a background ends with the text.
        assert to_formatted_text(printed) == [(style, text.rstrip("\n")), ("", "\n")]

    _NOTES = [
        ("add_system", "class:transcript.system", ""),
        ("add_error", "class:transcript.error", "[ERROR] "),
        ("add_warning", "class:transcript.warning", "[WARN] "),
        ("add_success", "class:transcript.success", "[OK] "),
    ]

    @pytest.mark.parametrize("method, style, prefix", _NOTES, ids=[n[0] for n in _NOTES])
    @pytest.mark.parametrize(
        "content",
        [
            HTML("<b>disk</b> full"),
            FormattedText([("class:b", "disk"), ("", " full")]),
            [("class:b", "disk"), ("", " full")],
        ],
        ids=["HTML", "FormattedText", "list"],
    )
    def test_formatted_text_is_shown_formatted_in_its_style(self, method, style, prefix, content):
        """It printed its repr, HTML('<b>disk</b> full'): the note's style
        under the text's own."""
        session = _session()
        getattr(session, method)(content)

        fragments = [
            *([(style, prefix)] if prefix else []),
            (f"{style} class:b", "disk"),
            (style, " full"),
            ("", "\n"),
        ]
        (entry,) = _entries(session)
        assert (entry.kind, entry.fragments) == ("formatted", fragments)
        (printed,) = session._display.kept
        assert to_formatted_text(printed) == fragments

    @pytest.mark.parametrize("method", [n[0] for n in _NOTES])
    @pytest.mark.parametrize(
        "content",
        [42, None, KeyError("k"), lambda: "hi", [("bold", 1)], ANSI("\x1b[38;2;300;0;0mX")],
        ids=["int", "None", "exception", "callable", "text not a str", "ANSI color over 255"],
    )
    def test_something_that_isnt_text_is_refused_and_not_kept(self, method, content):
        session = _session()
        with pytest.raises(ValueError, match=rf"{method}\(\) takes"):
            getattr(session, method)(content)
        assert _entries(session) == []
        assert session._display.kept == []


class TestInputEcho:
    def test_an_echoed_input_is_the_prompt_and_the_text_on_one_line(self):
        session = _session(message="you> ")
        session._display.user_input(session._get_prompt_string(), "hello")

        fragments = [
            ("class:transcript.user-prefix", "you> "),
            ("class:transcript.user-message", "hello"),
            ("", "\n"),
        ]
        (entry,) = _entries(session)
        assert (entry.kind, entry.fragments) == ("formatted", fragments)
        (printed,) = session._display.kept
        assert to_formatted_text(printed) == fragments


_FRAGMENTS = [("bold", "Title: "), ("", "Content")]


class TestAddResponse:
    @pytest.mark.parametrize(
        "content", [FormattedText(_FRAGMENTS), list(_FRAGMENTS)], ids=["FormattedText", "list"]
    )
    def test_formatted_text_is_printed_and_kept_with_a_newline(self, content):
        session = _session()
        session.add_response(content)

        # Ended as a str response is: a newline (a blank line after it).
        ended = [*_FRAGMENTS, ("", "\n")]
        (entry,) = _entries(session)
        assert (entry.kind, entry.fragments) == ("formatted", ended)
        (printed,) = session._display.kept
        assert to_formatted_text(printed) == ended

    @pytest.mark.parametrize(
        "content",
        [
            FormattedText(_FRAGMENTS),
            list(_FRAGMENTS),
            HTML("<b>Title: </b>Content"),
            ANSI("\x1b[1mTitle: \x1b[0mContent"),
        ],
        ids=["FormattedText", "list", "HTML", "ANSI"],
    )
    def test_formatted_text_reaches_the_terminal_as_its_text(self, content):
        """prompt_toolkit's print shows a plain list as its repr, and an
        object it doesn't take as a str: the terminal gets the text, as the
        transcript does."""
        terminal = io.StringIO()
        output = Vt100_Output(terminal, lambda: Size(rows=24, columns=80), term="xterm")
        with create_app_session(output=output):
            session = ThinkingPromptSession()
            session.add_response(content)

        printed = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", terminal.getvalue())
        assert "Title: Content" in printed
        assert "(" not in printed
        (entry,) = _entries(session)
        assert fragment_list_to_text(entry.fragments) == "Title: Content\n"

    @pytest.mark.parametrize(
        "content",
        [FormattedText([("", "answer")]), [("bold", "answer")], HTML("answer"), ANSI("answer")],
        ids=["FormattedText", "list", "HTML", "ANSI"],
    )
    def test_formatted_text_is_spaced_as_a_str_is(self, content):
        """A blank line after it, as after every message: it had none."""
        def printed(given: Any) -> str:
            return _shown(_terminal(lambda s: s.add_response(given)))

        assert printed(content) == printed("answer")

    @pytest.mark.parametrize(
        "content",
        [
            42,
            None,
            lambda: "hi",
            ["ab", "cd"],
            [("bold",)],
            [("bold", 1)],
            [("a", "text")],
            ANSI("\x1b[38;2;300;0;0mX"),
            HTML('<style fg="nope">x</style>'),
        ],
        ids=[
            "int", "None", "callable", "strings", "short pair", "text not a str", "bad style",
            "ANSI color over 255", "HTML bad color",
        ],
    )
    def test_something_that_isnt_text_is_refused_and_not_kept(self, content):
        """Kept, a bad fragment would fail every repaint after it."""
        session = _session()
        with pytest.raises(ValueError, match=r"add_response\(\) takes"):
            session.add_response(content)
        assert _entries(session) == []
        assert session._display.kept == []

    def test_a_fragment_can_name_style_classes(self):
        """The check read a class name as a color and refused it."""
        session = _session()
        session.add_response([("class:transcript.system bold", "note")])
        (entry,) = _entries(session)
        assert entry.fragments == [("class:transcript.system bold", "note"), ("", "\n")]

    def test_markdown_takes_a_str(self):
        session = _session()
        with pytest.raises(ValueError, match=r"add_response\(markdown=True\) takes a str"):
            session.add_response(HTML("<b>x</b>"), markdown=True)
        assert _entries(session) == []

    def test_a_sequence_of_pairs_is_formatted_text(self):
        session = _session()
        session.add_response((("bold", "Title: "), ("", "Content")))
        (entry,) = _entries(session)
        assert entry.fragments == [*_FRAGMENTS, ("", "\n")]

    def test_a_markdown_table_is_drawn_as_a_table(self):
        """Before Rich 13.4 a table printed as one line of pipes."""
        pytest.importorskip("rich")
        session = _session()
        session.add_response("| Name | Size |\n|------|------|\n| docs | 12 |", markdown=True)
        (printed,) = echoed(session._display)
        assert "|" not in printed and "---" not in printed
        assert re.search(r"Name\s+Size", printed) and re.search(r"docs\s+12", printed)

    def test_a_markdown_table_cell_keeps_all_its_pieces(self):
        """Before Rich 13.5 a cell kept only its last inline piece:
        `**bold** text` showed " text"."""
        pytest.importorskip("rich")
        session = _session()
        session.add_response(
            "| name | notes |\n|---|---|\n"
            "| **bold** text | see [the docs](https://u.example) now |\n| `code` here | plain |",
            markdown=True,
        )
        (printed,) = echoed(session._display)
        assert re.search(r"bold text\s+see the docs now", printed), printed
        assert re.search(r"code here\s+plain", printed), printed

    def test_a_folded_word_beside_wide_characters_keeps_its_text(self):
        """Before Rich 13.7 a word folded on a line holding CJK lost
        characters: with a link's URL inline, a CJK sentence lost its end."""
        pytest.importorskip("rich")
        session = _session_at(80)
        sentence = (
            "请参阅[官方文档](https://docs.python.org/3/library/asyncio-task.html#asyncio.wait_for)"
            "了解更多信息，这个函数在超时的时候会取消任务并抛出异常，所以你需要小心处理。"
        )
        session.add_response(sentence, markdown=True)
        (printed,) = echoed(session._display)
        assert "所以你需要小心处理。" in printed.replace("\n", "").replace(" ", "")

    def test_markdown_is_printed_rendered_and_kept_as_its_source(self):
        pytest.importorskip("rich")
        source = "# Title\n\n- one\n- two"
        session = _session()
        session.add_response(source, markdown=True)

        (entry,) = _entries(session)
        assert (entry.kind, entry.source) == ("markdown", source)
        (printed,) = echoed(session._display)
        assert "Title" in printed
        assert "#" not in printed
        assert "• one" in printed


class TestAddCode:
    def test_code_is_printed_highlighted_and_kept_as_its_source(self):
        pytest.importorskip("pygments")
        source = "def hello():\n    return 'world'"
        session = _session()
        session.add_code(source)

        (entry,) = _entries(session)
        assert (entry.kind, entry.source, entry.language) == ("code", source, "python")
        (printed,) = session._display.kept
        assert isinstance(printed, ANSI)
        assert re.search(r"\x1b\[[0-9;]*mhello", printed.value)
        assert echoed(session._display) == [source + "\n"]

    def test_the_language_reaches_the_transcript(self):
        session = _session()
        session.add_code("let x = 1;", language="javascript")
        (entry,) = _entries(session)
        assert entry.language == "javascript"

    @pytest.mark.parametrize(
        "args,message",
        [
            ((None,), "code must be a str, got None"),
            ((123,), "code must be a str, got 123"),
            ((b"x = 1",), "code must be a str, got b'x = 1'"),
            (("x = 1", None), "language must be a str, got None"),
            (("x = 1", ["py"]), "language must be a str, got ['py']"),
        ],
        ids=["None", "int", "bytes", "language None", "language list"],
    )
    def test_code_and_language_are_strs(self, args, message):
        """add_code(None) raised AttributeError from inside the highlighter
        and left its entry in the transcript: every later repaint (a
        resize, set_theme(repaint=True)) raised on it, and the resize
        brought up prompt_toolkit's "Press ENTER" screen."""
        session = _session()
        with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
            session.add_code(*args)
        assert _entries(session) == []
        session.add_response("next")
        session.set_theme("dark", repaint=True)

    def test_code_that_fails_to_render_isnt_kept(self, monkeypatch):
        """Rendered before it's kept: a repaint can't meet what printing
        couldn't render."""
        import thinking_prompt.display as display

        def broken(*args: Any, **kwargs: Any) -> str:
            raise RuntimeError("highlighter")

        monkeypatch.setattr(display, "_highlight_code", broken)
        session = _session()
        with pytest.raises(RuntimeError):
            session.add_code("x = 1")
        assert _entries(session) == []


class TestAddRich:
    def test_the_renderable_is_printed_as_rich_draws_it_and_kept_as_drawn(self, monkeypatch):
        pytest.importorskip("rich")
        from rich.panel import Panel

        monkeypatch.delenv("NO_COLOR", raising=False)
        session = _session()
        session.add_rich(Panel("boxed", border_style="green"))

        (printed,) = session._display.kept
        assert isinstance(printed, ANSI)
        # The panel's green corner: ╭, or ┌ where Rich can't tell the console
        # handles it (Windows without a console).
        assert re.search("\x1b\\[32m[╭┌]", printed.value)
        assert "boxed" in echoed(session._display)[0]
        (entry,) = _entries(session)
        assert (entry.kind, entry.source) == ("ansi", printed.value)


def _terminal(action: Any, **session: Any) -> str:
    """What ``action(session)`` writes to a real (vt100) terminal, for a
    session made with ``session``."""
    terminal = io.StringIO()
    output = Vt100_Output(terminal, lambda: Size(rows=24, columns=80), term="xterm")
    with create_app_session(output=output):
        action(ThinkingPromptSession(**session))
    return terminal.getvalue()


def _shown(raw: str) -> str:
    """``raw`` as the terminal shows it: its color codes dropped."""
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw)


# Text that, written raw, sets the terminal's window title.
_INJECTED = "\x01\x1b]0;pwned\x07\x02"


class TestBackgroundsEndWithTheirLine:
    """A newline written with a background color set makes the terminal
    fill the next line with it: a full-width bar after the line (the input
    echo, in the dark and light themes)."""

    @staticmethod
    def _bg_across_a_newline(raw: str) -> bool:
        """True if a newline in ``raw`` comes after a background color
        (48;…) with no color code between."""
        return re.search(r"\x1b\[[0-9;]*48;[0-9;]*m[^\x1b]*\n", raw) is not None

    @pytest.mark.parametrize("theme", ["dark", "light"])
    def test_the_input_echo(self, theme: str):
        raw = _terminal(lambda s: s._display.user_input(">>> ", "hello"), theme=theme)
        assert "hello" in raw and not self._bg_across_a_newline(raw), repr(raw)

    def test_a_message_with_a_background(self):
        from thinking_prompt import ThinkingPromptStyles

        theme = ThinkingPromptStyles.dark()
        theme.system_message = "bg:#202020 fg:#ffffff"
        raw = _terminal(lambda s: s.add_system("note"), theme=theme)
        assert "note" in raw and not self._bg_across_a_newline(raw), repr(raw)


def _session_at(columns: int) -> ThinkingPromptSession:
    """A session (keeping its console output) on a terminal ``columns`` wide."""
    with create_app_session(output=_ShortOutput(24, columns=columns)):
        return _session()


def _style_of(fragments: Any, text: str) -> str:
    """The style of the first character of ``text`` in ``fragments`` (one
    character each, as an ANSI parse gives them)."""
    fragments = to_formatted_text(fragments)
    return fragments[fragment_list_to_text(fragments).index(text)][0]


class TestLinks:
    """A link shows its text, then its URL in brackets, `the docs (URL)`,
    laid out by Rich within the width. Rich writes a link as an OSC 8
    hyperlink, which prompt_toolkit's ANSI parser doesn't know (it printed
    "8;id=…;URL" as text), and which hides the URL where the terminal
    doesn't support them."""

    def test_a_markdown_link_shows_its_text_and_url(self):
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_response("See [the docs](https://example.com/docs) for more.", markdown=True))
        assert "\x1b]" not in raw and "8;id=" not in raw
        assert "the docs (https://example.com/docs)" in _shown(raw)

    def test_rich_link_markup_shows_its_text_and_url(self):
        pytest.importorskip("rich")
        from rich.text import Text

        raw = _terminal(lambda s: s.add_rich(Text.from_markup("[link=https://e.com]site[/link] here")))
        assert "\x1b]" not in raw and "8;id=" not in raw
        assert "site (https://e.com) here" in _shown(raw)

    def test_a_link_keeps_its_url_where_rich_sees_a_legacy_windows_console(self, monkeypatch):
        """Rich writes no hyperlinks for a legacy Windows console, so the
        URL was lost on Windows: the session's output isn't one (it goes
        through prompt_toolkit)."""
        pytest.importorskip("rich")
        import rich.console

        monkeypatch.setattr(rich.console, "detect_legacy_windows", lambda: True)
        raw = _terminal(lambda s: s.add_response("See [the docs](https://example.com/docs) for more.", markdown=True))
        assert "the docs (https://example.com/docs)" in _shown(raw)
        raw = _terminal(lambda s: s.add_rich("[link=https://e.com]site[/link] here"))
        assert "site (https://e.com) here" in _shown(raw)

    @pytest.mark.parametrize("source, url", [
        ("Docs: <https://example.com/x>", "https://example.com/x"),
        ("Docs: [https://example.com/x](https://example.com/x)", "https://example.com/x"),
        ("Mail <me@example.com>", "me@example.com"),
    ], ids=["autolink", "text is the URL", "email"])
    def test_a_link_whose_text_is_its_url_shows_it_once(self, source, url):
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_response(source, markdown=True))
        assert _shown(raw).count(url) == 1

    @pytest.mark.parametrize("source, shown, gone", [
        ("<https://ja.wikipedia.org/wiki/日本>", "https://ja.wikipedia.org/wiki/日本", "%E6%97%A5"),
        ("<https://example.com/a%20b>", "https://example.com/a%20b", "a b"),
        # The joiners spell Persian words and join emoji: part of the text,
        # as Firefox's address bar keeps them (its bug 582186).
        ("<https://fa.wikipedia.org/wiki/می%E2%80%8Cخواهم>", "https://fa.wikipedia.org/wiki/می\u200cخواهم", "%E2%80%8C"),
        ("<https://example.com/👨%E2%80%8D👩>", "https://example.com/👨\u200d👩", "%E2%80%8D"),
    ], ids=["non-ASCII path", "an escaped space", "a zero-width non-joiner", "a zero-width joiner"])
    def test_an_autolink_markdown_it_rewrites_shows_its_url_once(self, source, shown, gone):
        """markdown-it encodes the URL it links to and decodes the text it
        shows, so they differed and the URL showed twice: `…/日本
        (…/%E6%97%A5%E6%9C%AC)`. Shown once, as written, but an escaped
        space stays escaped: decoded, the terminal can't open it whole."""
        pytest.importorskip("rich")
        printed = _shown(_terminal(lambda s: s.add_response(f"See {source} now.", markdown=True)))
        assert f"See {shown} now." in printed, printed
        assert gone not in printed

    @pytest.mark.parametrize("source, url", [
        ("[https://аpple.com/login](https://xn--pple-43d.com/login)", "https://xn--pple-43d.com/login"),
        ("<https://münchen.de/straße>", "https://xn--mnchen-3ya.de/stra%C3%9Fe"),
        ("<https://x.com/%E2%80%AEtxt.exe>", "https://x.com/%E2%80%AEtxt.exe"),
        ("<https://x.com/a%E2%80%8Bb>", "https://x.com/a%E2%80%8Bb"),
        ("<https://x.com/a%C2%ADb>", "https://x.com/a%C2%ADb"),
    ], ids=["a Cyrillic а in the host", "a non-ASCII host", "a right-to-left override", "a zero-width space",
            "a soft hyphen"])
    def test_a_link_whose_decoded_url_hides_something_shows_the_url_after_it(self, source, url):
        """Decoded, a host is no longer its punycode (a Cyrillic а looks
        like an a), and an invisible character is invisible (a
        right-to-left override turns "txt.exe" around): the URL as
        written, after the text, was the one sign."""
        pytest.importorskip("rich")
        printed = _shown(_terminal(lambda s: s.add_response(f"See {source} now.", markdown=True)))
        assert f"({url}) now." in printed, printed

    def test_a_link_to_a_url_with_a_broken_host_shows_it(self):
        """urlsplit() raises for an unclosed IPv6 host."""
        from thinking_prompt.rich_utils import _is_url

        assert not _is_url("http://[bad/日", "http://[bad/%E6%97%A5")

    def test_a_rich_link_whose_decoded_url_hides_something_shows_the_url_after_it(self):
        pytest.importorskip("rich")
        from rich.text import Text

        text = Text.from_markup("[link=https://xn--pple-43d.com/login]https://аpple.com/login[/link] now")
        printed = _shown(_terminal(lambda s: s.add_rich(text)))
        assert "(https://xn--pple-43d.com/login) now" in printed, printed

    @staticmethod
    def _plain(ansi: str) -> str:
        return re.sub(r"\x1b\[[0-9;]*m", "", ansi)

    def test_an_image_shows_its_mark_alt_and_url(self):
        pytest.importorskip("rich")
        from thinking_prompt.rich_utils import _markdown_to_ansi

        shown = self._plain(_markdown_to_ansi("![alt text](https://img.example/a.png)", width=60))
        assert "🌆 alt text (https://img.example/a.png)" in shown

    def test_an_image_inside_a_link_shows_the_links_url_only(self):
        pytest.importorskip("rich")
        from thinking_prompt.rich_utils import _markdown_to_ansi

        shown = self._plain(_markdown_to_ansi("[![logo](https://img.example/logo.png)](https://example.com)", width=60))
        assert "🌆 logo (https://example.com)" in shown
        assert "img.example" not in shown

    def test_an_image_in_a_table_is_listed_under_it(self):
        pytest.importorskip("rich")
        from thinking_prompt.rich_utils import _markdown_to_ansi

        shown = self._plain(_markdown_to_ansi("| a | b |\n|---|---|\n| x | ![chart](https://e.com/c.png) |", width=60))
        assert "🌆 chart" in shown
        assert shown.rstrip().endswith("chart (https://e.com/c.png)")

    def test_a_text_link_in_two_styled_pieces_gets_its_url_once(self):
        pytest.importorskip("rich")
        from rich.text import Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        text = Text.assemble(
            ("the", "bold link https://example.com"), (" docs", "italic link https://example.com"), " end"
        )
        assert self._plain(_renderable_to_ansi(text, width=60)).strip() == "the docs (https://example.com) end"

    @pytest.mark.parametrize("make, shown", [
        (lambda Text: Text.from_markup(
            "[link=https://a.example]one [link=https://b.example]two[/link] three[/link] end"),
         "one two (https://b.example) three (https://a.example) end"),
        # A link inside a link that ends with it: the outer URL after its
        # own text, not the inner link's.
        (lambda Text: Text.from_markup("[link=https://a.example]Read the [link=https://b.example]guide[/link][/link]"),
         "Read the (https://a.example) guide (https://b.example)"),
        # Two links over the same text: the later one's (Rich applies it).
        (lambda Text: Text.from_markup("[link=https://a.example][link=https://b.example]x[/link][/link] end"),
         "x (https://b.example) end"),
    ], ids=["inside", "inside, ending with it", "over it"])
    def test_a_text_link_inside_another_shows_each_url_once(self, make, shown):
        """The links' spans were taken in order of their starts, and their
        ends ran backwards: "three" printed twice, the URLs out of place."""
        pytest.importorskip("rich")
        from rich.text import Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        assert self._plain(_renderable_to_ansi(make(Text), width=80)).strip() == shown

    def test_text_links_that_overlap_each_show_their_url_after_their_own_text(self):
        pytest.importorskip("rich")
        from rich.text import Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        text = Text("abcdef")
        text.stylize("link https://a.example", 0, 4)
        text.stylize("link https://b.example", 2, 6)
        # No space between them in the text, none after the first URL (as
        # for two links side by side).
        assert self._plain(_renderable_to_ansi(text, width=80)).strip() == "ab (https://a.example)cdef (https://b.example)"

    def test_a_styled_link_is_written_in_one_piece(self):
        """Its text was styled a character at a time: Rich wrote each in a
        code of its own, 4 to 10 times the text a box or the transcript
        holds."""
        pytest.importorskip("rich")
        from rich.text import Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        raw = _renderable_to_ansi(Text.from_markup("See [bold link=https://a.example]the guide[/bold link] first."), width=80)
        assert "the guide" in raw

    def test_a_link_span_past_the_texts_end_is_shown_as_rich_shows_it(self):
        """A Text built with such a span raised IndexError; Rich prints it."""
        pytest.importorskip("rich")
        from rich.text import Span, Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        text = Text("abc def", spans=[Span(0, 10, "link https://a.example")])
        assert self._plain(_renderable_to_ansi(text, width=80)).strip() == "abc def (https://a.example)"

    def test_a_text_links_url_comes_before_the_blank_its_text_ends_with(self):
        """It came after: "foo  (URL)bar"."""
        pytest.importorskip("rich")
        from rich.text import Text

        from thinking_prompt.rich_utils import _renderable_to_ansi

        text = Text.from_markup("[link=https://a.example]foo [/link]bar")
        assert self._plain(_renderable_to_ansi(text, width=80)).strip() == "foo (https://a.example) bar"

    def test_a_text_link_with_blank_text_shows_its_url_alone(self):
        pytest.importorskip("rich")
        from thinking_prompt.rich_utils import _renderable_to_ansi

        shown = self._plain(_renderable_to_ansi("see [link=https://example.com] [/link] end", width=60))
        assert "https://example.com end" in shown and "(" not in shown

    @pytest.mark.parametrize("markup, line", [
        ("see [link=https://example.com][b]the[/b] docs[/link] now", "the docs (https://example.com)"),
        ("[link=https://example.com]docs[/link] and [link=https://example.com]docs[/link]",
         "docs (https://example.com)"),
    ], ids=["two styles", "the same link twice"])
    def test_a_panels_link_is_listed_once(self, markup, line):
        pytest.importorskip("rich")
        from rich.panel import Panel

        from thinking_prompt.rich_utils import _rich_to_ansi

        listed = self._plain(_rich_to_ansi(Panel(markup), width=40)).split("╯", 1)[1].strip()
        assert listed == line

    def test_a_panels_link_rich_wrapped_is_listed_once(self):
        pytest.importorskip("rich")
        from rich.panel import Panel

        from thinking_prompt.rich_utils import _rich_to_ansi

        panel = Panel("[link=https://example.com/a/long/path]the documentation for this very long link text[/link]")
        listed = self._plain(_rich_to_ansi(panel, width=30)).split("╯", 1)[1]
        assert listed.count("(https://") == 1
        assert " ".join(listed.split()).startswith("the documentation for this very long link text")

    def test_a_rich_link_showing_its_url_with_an_escaped_space_decoded_keeps_the_url(self):
        """Its text is the URL decoded, which the terminal can't open
        whole: the URL as written follows it."""
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_rich("[link=https://e.com/a%20b]https://e.com/a b[/link] end"))
        assert "https://e.com/a b (https://e.com/a%20b) end" in _shown(raw)

    @pytest.mark.parametrize("source", [
        "See [](https://e.com/empty) here.",
        "See [ ](https://e.com/empty) here.",
        "See ![](https://e.com/empty) here.",
    ], ids=["link", "link with a space", "image"])
    def test_a_link_with_no_text_shows_its_url(self, source):
        """It showed nothing."""
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_response(source, markdown=True))
        assert "https://e.com/empty here." in _shown(raw)

    def test_rich_markup_with_no_link_text_shows_its_url(self):
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_rich("See [link=https://e.com/empty] [/link] here."))
        assert "https://e.com/empty" in _shown(raw)

    def test_a_markdown_tables_links_are_listed_under_it(self):
        """Rich cuts a cell's word longer than its column with "…", as a
        URL always is."""
        pytest.importorskip("rich")
        urls = [
            "https://www.python-httpx.org/async/",
            "https://rich.readthedocs.io/en/stable/introduction.html",
            "https://docs.python.org/3/library/asyncio.html",
        ]
        source = (
            "| Library | What it does | Docs |\n|---|---|---|\n"
            f"| httpx | An async HTTP client with HTTP/2 | [docs]({urls[0]}) |\n"
            f"| rich | Rich text and beautiful formatting | [rich docs]({urls[1]}) |\n"
            f"| asyncio | The standard event loop | [asyncio]({urls[2]}) |\n"
        )
        session = _session_at(80)
        session.add_response(source, markdown=True)
        (printed,) = echoed(session._display)
        lines = printed.splitlines()
        assert max(len(line) for line in lines) <= 80, printed
        for url in urls:
            assert any(url in line for line in lines), (url, printed)

    def test_rich_text_link_text_takes_markdown_link(self):
        pytest.importorskip("rich")
        from thinking_prompt import ThinkingPromptStyles

        session = _session(theme=ThinkingPromptStyles(markdown_link="bold", markdown_link_url="italic"))
        session.add_rich("See [link=https://e.com/d]the docs[/link] now.")
        (printed,) = session._display.kept
        text, url = _style_of(printed, "the docs"), _style_of(printed, "https://e.com/d")
        assert "bold" in text and "italic" not in text
        assert "italic" in url

    def test_an_image_shows_its_text_and_url(self):
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_response("![a chart](https://e.com/c.png)", markdown=True))
        assert "a chart (https://e.com/c.png)" in _shown(raw)

    def test_a_links_formatted_text_keeps_its_format(self):
        pytest.importorskip("rich")
        raw = _terminal(lambda s: s.add_response("See [**the** docs](https://e.com) now.", markdown=True))
        assert "the docs (https://e.com) now." in _shown(raw)
        assert re.search(r"\x1b\[[0-9;]*1[0-9;]*mthe", raw)  # "the" bold

    def test_markdown_link_styles_the_text_and_markdown_link_url_the_url(self):
        """markdown_link styled nothing, and markdown_link_url the text."""
        pytest.importorskip("rich")
        from thinking_prompt import ThinkingPromptStyles

        session = _session(theme=ThinkingPromptStyles(markdown_link="bold", markdown_link_url="italic"))
        session.add_response("See [the docs](https://e.com/d) now.", markdown=True)
        (printed,) = session._display.kept
        text, url = _style_of(printed, "the docs"), _style_of(printed, "https://e.com/d")
        assert "bold" in text and "italic" not in text
        assert "italic" in url and "bold" not in url

    @pytest.mark.parametrize("source", [
        "A paragraph long enough to wrap, with [a link to the docs](https://example.com/docs/page) in it and more words after.",
        "> A quote with [a link](https://example.com/quoted/page) near the end of a line of text here.",
        "[one](https://example.com/one) [two](https://example.com/two) [three](https://example.com/three)",
        "- an item with [a short link](https://example.com/short) in it, wrapping onto a second line",
        "| Name | Link |\n|------|------|\n| docs | [here](https://example.com/table-docs) |",
    ], ids=["paragraph", "quote", "links on one line", "list item", "table"])
    def test_markdown_with_links_stays_within_the_width(self, source):
        """The URL was put in after Rich laid the text out, so lines ran
        past the width and the terminal broke them mid-word."""
        pytest.importorskip("rich")
        session = _session_at(40)
        session.add_response(source, markdown=True)
        (printed,) = echoed(session._display)
        assert max(len(line) for line in printed.splitlines()) <= 40, printed

    def test_a_heading_with_a_link_is_underlined_once(self):
        """The rule was as long as the heading's text, its URL now in it:
        wider than the line, it wrapped into a second rule."""
        pytest.importorskip("rich")
        session = _session_at(80)
        session.add_response("# Getting started with the [Anthropic SDK](https://docs.anthropic.com/en/api/client-sdks)", markdown=True)
        (printed,) = echoed(session._display)
        rules = [line for line in printed.splitlines() if line.strip() and not line.strip(" ─")]
        assert len(rules) == 1, printed

    def test_a_url_that_fits_a_line_isnt_broken_by_a_newline(self):
        """The terminal finds a URL on its line: one cut by a newline opens
        a wrong page. (One longer than a line Rich folds.)"""
        pytest.importorskip("rich")
        url = "https://example.com/" + "a" * 50
        raw = _terminal(lambda s: s.add_response(f"See the long sentence before [the docs]({url}) for more.", markdown=True))
        assert url in _shown(raw)

    def test_rich_text_with_a_link_stays_within_the_width(self):
        pytest.importorskip("rich")
        session = _session_at(40)
        session.add_rich("Some words before [link=https://example.com/a/long/page]the link[/link] and after it")
        (printed,) = echoed(session._display)
        assert max(len(line) for line in printed.splitlines()) <= 40, printed
        assert "the link (https://example.com/a/long/page)" in " ".join(printed.split())

    def test_a_panels_links_are_listed_under_it(self):
        """Its right border was pushed out of line."""
        pytest.importorskip("rich")
        from rich.panel import Panel

        session = _session_at(40)
        session.add_rich(Panel("See [link=https://e.com/docs]the docs[/link] and [link=https://e.com]https://e.com[/link]."))
        (printed,) = echoed(session._display)
        lines = printed.splitlines()
        assert {len(line) for line in lines[:3]} == {40}, printed  # the panel
        assert "See the docs and https://e.com." in lines[1]
        assert lines[3:] == ["the docs (https://e.com/docs)", "https://e.com"]

    def test_a_panels_two_links_to_one_url_are_listed_apart(self):
        """Rich gives both the same link id: they were listed as one,
        "firstsecond (URL)"."""
        pytest.importorskip("rich")
        from rich.panel import Panel

        session = _session_at(60)
        session.add_rich(Panel("[link=https://e.com/u]first[/link] and [link=https://e.com/u]second[/link]"))
        (printed,) = echoed(session._display)
        assert printed.splitlines()[3:] == ["first (https://e.com/u)", "second (https://e.com/u)"]

    def test_a_listed_url_moves_whole_to_the_next_line(self):
        """The lines under a Panel were left to the terminal to wrap: it
        broke the URL."""
        pytest.importorskip("rich")
        from rich.panel import Panel

        url = "https://example.com/docs/install"
        session = _session_at(40)
        session.add_rich(Panel(f"[link={url}]a link text that is long enough to wrap[/link]"))
        (printed,) = echoed(session._display)
        lines = printed.splitlines()
        assert max(len(line) for line in lines) <= 40, printed
        assert any(url in line for line in lines), printed

    def test_a_boxs_streamed_rich_text_keeps_the_space_after_a_link(self):
        """Before Rich 14.3, text wider than its console lost the space
        that ends it: the console was widened to the text before its URL
        went in."""
        pytest.importorskip("rich")
        session = _session_at(40)
        box = session.start_thinking()
        box.append_rich("[link=https://example.com/docs/a-fairly-long-page-name]the guide[/link] ")
        box.append_rich("next")
        assert _shown(box.text).endswith(") next")

    def test_a_boxs_rich_text_keeps_no_escapes(self):
        pytest.importorskip("rich")
        session = _session()
        box = session.start_thinking()
        box.append_rich(f"[link=https://e.com]site[/link] {_INJECTED}\n")
        assert "\x1b]" not in box.text and "\x01" not in box.text
        assert "site (https://e.com)" in _shown(box.text)


class TestEscapesInRichOutput:
    """prompt_toolkit writes what's between \x01 and \x02 to the terminal
    raw, so text (a model's answer) could set the window title or the
    clipboard."""


    @pytest.mark.parametrize("path", ["markdown", "rich", "code"])
    @pytest.mark.parametrize("injected", [_INJECTED, "\x9d0;pwned\x07"], ids=["marked", "C1"])
    def test_escapes_in_the_text_never_reach_the_terminal_raw(self, path: str, injected: str):
        """Nor C1 controls (U+009D starts an OSC, U+009B a CSI)."""
        pytest.importorskip("rich")
        pytest.importorskip("pygments")
        text = f"a {injected} b"
        if path == "markdown":
            raw = _terminal(lambda s: s.add_response(text, markdown=True))
        elif path == "rich":
            raw = _terminal(lambda s: s.add_rich(text))
        else:
            raw = _terminal(lambda s: s.add_code(f"x = '{text}'"))
        assert "\x1b]0;" not in raw and "\x01" not in raw and "\x9d" not in raw


# Color codes prompt_toolkit's parser raised on, at print and at every
# repaint after (the entry is kept): a component over 255 (the color
# "#12c0000"), a digit that isn't ASCII (int("²")).
_BAD_CODES = {
    "color over 255": "\x1b[38;2;300;0;0m",
    "background over 255": "\x1b[48;2;0;0;300m",
    "superscript digit": "\x1b[²m",
    "circled digit": "\x1b[①m",
    # The parser drops an ESC and the character after it: here the second
    # ESC, so what follows isn't a sequence; and the code after a dropped
    # one mustn't meet the ESC before it.
    "ESC before a cursor move": "\x1b\x1b[K[38;2;300;0;0m",
    "ESC before a C1 CSI": "\x1b\x9b\x1b[38;2;256;0;0m",
    "ESC before a bad digit": "\x1b\x1b[²m[²m",
    # int() refuses a string of more than 4,300 digits: the parser int()s
    # the numbers of every sequence, a cursor move's too.
    "5,000 digits": "\x1b[" + "1" * 5000 + "m",
    "5,000 zeros before a number": "\x1b[" + "0" * 5000 + "31m",
    "5,000 zeros in a true color": "\x1b[38;2;" + "0" * 5000 + "1;2;3m",
    "a 5,000-digit cursor move": "\x1b[" + "9" * 5000 + "C",
    "5,000 zeros before a cursor move": "\x1b[" + "0" * 5000 + "5C",
    # The parser takes a \x01 right after a run's \x02 as text, and parses
    # what follows it.
    # U+009B starts a sequence as ESC [ does.
    "C1 CSI bad digit": "\x9b²m",
    "C1 CSI color over 255": "\x9b38;2;300;0;0m",
    "a bad digit after a run": "\x01\x02\x01\x1b[²m\x02",
    "color over 255 after a run": "\x01\x1b[1m\x02\x01\x1b[38;2;300;0;0m\x02",
}


def _add(session: ThinkingPromptSession, path: str, text: str) -> None:
    """Print ``text`` as markdown, Rich markup or code."""
    if path == "markdown":
        session.add_response(text, markdown=True)
    elif path == "rich":
        session.add_rich(text)
    else:
        session.add_code(f"x = '{text}'")


class TestMalformedColorCodes:
    @pytest.mark.parametrize("path", ["markdown", "rich", "code"])
    @pytest.mark.parametrize("code", _BAD_CODES.values(), ids=_BAD_CODES.keys())
    def test_text_with_one_prints_and_repaints(self, path: str, code: str):
        pytest.importorskip("rich")
        pytest.importorskip("pygments")

        def print_and_repaint(session: ThinkingPromptSession) -> None:
            _add(session, path, f"before {code}inside\x1b[0m after")
            session._display.print_now(session.app.output, session._display.printed_contents())

        assert _shown(_terminal(print_and_repaint)).count("after") == 2

    @pytest.mark.parametrize("code", _BAD_CODES.values(), ids=_BAD_CODES.keys())
    def test_a_welcome_message_with_one_prints_and_repaints(self, code: str):
        """A banner's color codes are kept, made safe: one raised when the
        session started."""
        from thinking_prompt import AppInfo

        def print_and_repaint(session: ThinkingPromptSession) -> None:
            session._print_welcome()
            session._display.print_now(session.app.output, session._display.printed_contents())

        raw = _terminal(print_and_repaint, app_info=AppInfo(name="App", welcome_message=f"before {code}inside\x1b[0m after"))
        assert _shown(raw).count("after") == 2

    def test_a_welcome_message_keeps_its_own_escapes_as_an_ansi_box_does(self):
        """Its zero-width text (a hyperlink the app wrote) and a cursor move
        are the app's own, as 0.4.1 printed them; only what the parser
        can't read is made safe."""
        from thinking_prompt import AppInfo

        link = "\x01\x1b]8;;https://docs.example\x1b\\\x02Docs\x01\x1b]8;;\x1b\\\x02"
        raw = _terminal(lambda s: s._print_welcome(), app_info=AppInfo(name="App", welcome_message=f"{link} A\x1b[5CB"))
        assert "\x1b]8;;https://docs.example" in raw
        assert "A     B" in _shown(raw)

    @pytest.mark.parametrize("path", ["markdown", "rich", "code"])
    def test_a_cursor_move_isnt_spaces(self, path: str):
        """\x1b[9999C made 9,999 spaces."""
        pytest.importorskip("rich")
        pytest.importorskip("pygments")
        raw = _terminal(lambda s: _add(s, path, "a\x1b[9999Cb"))
        assert "a" + " " * 10 not in _shown(raw)

    def test_an_ansi_box_takes_a_long_sequence_a_character_at_a_time(self):
        """Each piece made it look again at the whole sequence so far: 20,000
        digits took seconds. One that long is no sequence: it's dropped."""
        import time

        from thinking_prompt.thinking_control import _AnsiStream

        stream = _AnsiStream()
        start = time.perf_counter()
        for char in "\x1b[" + "1" * 20000 + "mtext":
            stream.feed(char)
        assert time.perf_counter() - start < 1.0
        assert len(stream._cut) <= 256

    @pytest.mark.parametrize("cut", [False, True], ids=["whole", "streamed in two"])
    @pytest.mark.parametrize("code", _BAD_CODES.values(), ids=_BAD_CODES.keys())
    def test_an_ansi_box_draws_one(self, code: str, cut: bool):
        """It raised at every frame."""
        from prompt_toolkit.styles import Style

        from thinking_prompt.thinking_control import ThinkingBoxControl

        text = f"before {code}inside\x1b[0m after\n"
        content = [text[: text.index(code) + 4] if cut else text]
        control = ThinkingBoxControl(lambda: content[0], max_collapsed_lines=5, content_format="ansi")
        control.create_content(80, 5)
        content[0] = text
        drawn = control.create_content(80, 5)
        fragments = [fragment for i in range(drawn.line_count) for fragment in drawn.get_line(i)]
        for style, *_ in fragments:
            Style([]).get_attrs_for_style_str(style)  # raises for a color it can't use
        assert "inside after" in fragment_list_to_text(fragments)


def _printable(fragments: Any) -> None:
    """Print ``fragments`` to a terminal: prompt_toolkit raises at a style
    it can't use (the stuck "Press ENTER" screen, in the app)."""
    from prompt_toolkit.output.color_depth import ColorDepth
    from prompt_toolkit.renderer import print_formatted_text as print_to_output
    from prompt_toolkit.styles import Style

    output = Vt100_Output(io.StringIO(), lambda: Size(rows=24, columns=80), term="xterm-256color")
    print_to_output(output, fragments, Style([]), color_depth=ColorDepth.DEPTH_24_BIT)


def _streamed(chunks: Any) -> Any:
    """What an "ansi" box's parse of ``chunks``, fed one after another, makes."""
    from thinking_prompt._text import coalesce
    from thinking_prompt.thinking_control import _AnsiStream

    stream = _AnsiStream()
    fragments: list[Any] = []
    for chunk in chunks:
        fragments += stream.feed(chunk)
    return coalesce(fragments)


class TestTheParsersStateFromChunkToChunk:
    """Where prompt_toolkit's parser is when a text ends (outside zero-width
    text, just after a run, inside one passed on open), carried to the
    next: each of these missed, the parser met a bad code and raised."""

    @pytest.mark.parametrize("text", [
        # After a run, a \x01 is text; the \x01 after it starts a run.
        "\x01a\x02\x01\x01b\x02\x01\x1b[\xb2m\x02",
        # A color code ends "just after a run".
        "\x01a\x02\x1b[31m\x01b\x02\x01\x1b[\xb2m\x02",
    ], ids=["a \\x01 read as text, then a run", "a color code, then a run"])
    def test_a_text_draws_whole_and_a_character_at_a_time(self, text):
        from thinking_prompt._text import fixed_sequences

        _printable(to_formatted_text(ANSI(fixed_sequences(text).text)))
        assert _streamed(text) == _streamed([text])
        _printable(_streamed(text))

    @pytest.mark.parametrize("chunks", [
        # Text that ends a chunk after a run leaves it "outside".
        ["\x01a\x02x", "\x01\x02\x01\x1b[\xb2m\x02"],
        # A run passed on open is still open at the next chunk's end.
        ["\x01" + "x" * 5000, "yyy", "\x02\x01\x1b[\xb2m\x02 after"],
    ], ids=["text after a run ends a chunk", "a long run open over three chunks"])
    def test_chunks_draw_as_the_whole_text_does(self, chunks):
        streamed = _streamed(chunks)
        _printable(streamed)
        assert streamed == _streamed(["".join(chunks)])

    def test_every_short_text_draws_and_streams_as_it_does_whole(self):
        """Every text of up to 6 pieces of those that move the parser's
        state (19,530 texts), whole, split at each piece, and a character
        at a time; a random fuzz rarely lines them up."""
        import itertools

        from thinking_prompt._text import fixed_sequences

        pieces = ["\x01", "\x02", "x", "\x1b[31m", "\x1b[\xb2m"]
        for length in range(1, 7):
            for combo in itertools.product(pieces, repeat=length):
                text = "".join(combo)
                for colors_only in (False, True):
                    _printable(to_formatted_text(ANSI(fixed_sequences(text, colors_only=colors_only).text)))
                whole = _streamed([text])
                _printable(whole)
                cuts = list(itertools.accumulate(len(piece) for piece in combo))[:-1]
                for chunks in [*([text[:cut], text[cut:]] for cut in cuts), list(text)]:
                    assert _streamed(chunks) == whole, (text, chunks)


# Control characters a terminal acts on: U+009D starts an OSC (this one
# sets the window title), U+009B a CSI (this one clears the screen); BEL
# rings, BS moves back, SO switches to the line-drawing set, CR to the
# line's start.
_CONTROLS = "\x9d0;pwned\x9c \x9b2J \x07 \x08 \x0e \r"


def _plain_box(session: ThinkingPromptSession, text: str) -> None:
    box = session.start_thinking()
    box.append(text)
    box.finish()


class TestControlCharactersInPlainText:
    """prompt_toolkit's print replaces only ESC: C1 controls, and C0 ones
    but newline and tab, reached the terminal raw from plain text."""

    @pytest.mark.parametrize("print_it", [
        lambda s, text: s.add_response(text),
        lambda s, text: s.add_system(text),
        lambda s, text: s.add_error(text),
        lambda s, text: s.add_response(FormattedText([("bold", text)])),
        lambda s, text: s._display.user_input(">>> ", text),
        _plain_box,
    ], ids=["response", "system", "error", "formatted text", "input echo", "plain box echo"])
    def test_none_reaches_the_terminal(self, print_it):
        def print_and_repaint(session: ThinkingPromptSession) -> None:
            print_it(session, f"before {_CONTROLS} after\tend")
            session._display.print_now(session.app.output, session._display.printed_contents())

        raw = _terminal(print_and_repaint, thinking_echo=True)
        for control in "\x9d\x9c\x9b\x07\x08\x0e\r":
            assert control not in raw.replace("\r\n", "\n"), repr(control)
        assert _shown(raw).count("after\tend") == 2

    def test_an_escape_the_app_marks_zero_width_is_its_own(self):
        """prompt_toolkit writes the text between \\x01 and \\x02 of an
        ANSI() as given: an app's own hyperlink, say."""
        link = "\x1b]8;;https://e.com\x1b\\"
        raw = _terminal(lambda s: s.add_response(ANSI(f"\x01{link}\x02site")))
        assert link in raw


class TestRichWidth:
    """Rich lays its output out at the width of the session's terminal,
    which needn't be the process's (here there's none: Rich alone would
    take 80 columns)."""

    def test_add_rich_lays_a_panel_out_at_the_terminal_width(self):
        pytest.importorskip("rich")
        from rich.panel import Panel

        session = _session_at(40)
        session.add_rich(Panel("boxed"))
        (printed,) = echoed(session._display)
        assert {len(line) for line in printed.splitlines()} == {40}

    def test_markdown_wraps_at_the_terminal_width(self):
        pytest.importorskip("rich")
        session = _session_at(40)
        session.add_response(" ".join(["word"] * 30), markdown=True)
        (printed,) = echoed(session._display)
        assert max(len(line) for line in printed.splitlines()) <= 40

    def test_a_panel_in_a_box_spans_the_terminal_width(self):
        """Not 9999 columns, wrapped into hundreds of rows."""
        pytest.importorskip("rich")
        from rich.panel import Panel

        session = _session_at(40)
        box = session.start_thinking()
        box.append_rich(Panel("boxed"))
        lines = fragment_list_to_text(to_formatted_text(ANSI(box.text))).splitlines()
        assert {len(line) for line in lines} == {40}

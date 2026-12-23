"""Tests for the box presentation of dialogs (thinking_prompt.dialog_box)."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import FloatContainer, FormattedTextControl, HSplit, Window, to_container
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.widgets import Button, Label, RadioList

from tests.helpers import open_on
from thinking_prompt.dialog import ButtonConfig, Dialog
from thinking_prompt.dialog_box import BoxPresenter, build_box
from thinking_prompt.dialog_scroll import TERMINAL_BUFFER_ROWS, ScrollRegion
from thinking_prompt.fields import (
    CheckboxField,
    ChecklistField,
    ChoiceField,
    SelectField,
    TextField,
)
from thinking_prompt.rows import OptionGroup


def _resolved_style(window: Window) -> str:
    """A Button window's style, resolved inside an app session (get_app())."""
    with create_pipe_input() as inp, create_app_session(input=inp, output=DummyOutput()):
        style = window.style
        return style() if callable(style) else style


class TestBuildBox:
    def test_builds_the_widget_with_one_button_per_config(self):
        view = build_box(Dialog("T", Label("Body"), [ButtonConfig("OK"), ButtonConfig("Cancel")]))
        assert view.widget is not None
        assert all(isinstance(b, Button) for b in view.buttons)
        assert [b.text for b in view.buttons] == ["OK", "Cancel"]

    def test_first_focused_button_is_the_initial_focus(self):
        view = build_box(Dialog("T", "B", [
            ButtonConfig("One", result=1),
            ButtonConfig("Two", result=2, focused=True),
            ButtonConfig("Three", result=3, focused=True),
        ]))
        assert view.focused_button is view.buttons[1]
        assert view.initial_focus is view.buttons[1].window

    def test_no_focused_flag_means_no_initial_focus(self):
        view = build_box(Dialog("T", "B", [ButtonConfig("One"), ButtonConfig("Two")]))
        assert view.focused_button is None
        assert view.initial_focus is None

    def test_a_text_body_is_the_region_and_text_only(self):
        view = build_box(Dialog("T", "Just text", [ButtonConfig("OK")]))
        regions = [c for c in walk(to_container(view.widget)) if isinstance(c, ScrollRegion)]
        assert regions == [view.region]
        assert view.text_only

    def test_a_body_with_a_cursor_stop_is_not_text_only(self):
        body = Window(FormattedTextControl("pick", focusable=True))
        view = build_box(Dialog("T", body, [ButtonConfig("OK")]))
        assert not view.text_only

    def test_button_style_is_added_to_the_button_window(self):
        view = build_box(Dialog("T", "B", [ButtonConfig("Danger", result=1, style="class:danger")]))
        assert "class:danger" in _resolved_style(view.buttons[0].window)

    def test_button_style_is_added_to_its_label_and_arrows(self):
        """After their own classes, which the theme's button rule paints:
        its colors didn't show in the dark and light themes."""
        view = build_box(Dialog("T", "B", [ButtonConfig("Danger", result=1, style="fg:ansired")]))
        shown = [f for f in view.buttons[0]._get_text_fragments() if f[1]]
        assert [f[1].strip() for f in shown] == ["<", "Danger", ">"]
        assert all(f[0].endswith(" fg:ansired") for f in shown), shown

    def test_focused_and_style_apply_in_subclass_dialogs(self):
        class Styled(Dialog):
            def get_buttons(self):
                return [ButtonConfig("One"), ButtonConfig("Two", focused=True, style="class:danger")]

        view = build_box(Styled())
        assert view.focused_button is view.buttons[1]
        assert "class:danger" in _resolved_style(view.buttons[1].window)

    def test_a_button_runs_the_dialog_click_logic(self):
        loop = asyncio.new_event_loop()
        try:
            dialog = Dialog("T", "B", [ButtonConfig("A", result="a")])
            future = open_on(dialog, loop)
            build_box(dialog).buttons[0].handler()
            assert future.result() == "a"
        finally:
            loop.close()

    def test_tuple_buttons_raise_with_migration_hint(self):
        class Old(Dialog):
            def get_buttons(self):
                return [("OK", lambda: None)]

        with pytest.raises(TypeError, match=r"Use ButtonConfig\(label, handler=\.\.\.\)"):
            build_box(Old())

    def test_a_list_that_scrolls_itself_is_not_in_a_region(self):
        view = build_box(Dialog("T", RadioList([("a", "A"), ("b", "B")]), [ButtonConfig("OK")]))
        assert not any(isinstance(c, ScrollRegion) for c in walk(to_container(view.widget)))

    def test_a_list_under_text_scrolls_in_a_region(self):
        """Squeezed in a body with text above it, the list would leave the
        text cut off with nothing to scroll it: the body scrolls as one."""
        body = HSplit([Label("Pick:"), RadioList([("a", "A"), ("b", "B")])])
        view = build_box(Dialog("T", body, [ButtonConfig("OK")]))
        assert view.region is not None and not view.text_only

    def test_a_body_with_several_stops_scrolls_in_a_region(self):
        group = OptionGroup(["a", "b"], multiple=True)
        view = build_box(Dialog("T", HSplit([r.window for r in group.rows]), [ButtonConfig("OK")]))
        assert view.region is not None and not view.text_only

    def test_a_lone_choice_list_scrolls_in_a_region(self):
        """Each of a choice list's options is a stop: the list scrolls in a
        region, as a check list does."""
        view = build_box(Dialog(
            "T", "Pick:", [ButtonConfig("OK")], fields=[ChoiceField("c", "", options=["a", "b"])]
        ))
        assert any(isinstance(c, ScrollRegion) for c in walk(to_container(view.widget)))

    @pytest.mark.parametrize("make", [
        lambda: CheckboxField("f", "Flag"),
        lambda: TextField("f", "Name"),
        lambda: SelectField("f", "Size", options=["s", "m"]),
        lambda: ChecklistField("f", "", options=["a"]),
        lambda: ChoiceField("f", "", options=["a"]),
    ], ids=["checkbox", "text", "select", "one-option checklist", "one-option choice list"])
    def test_text_and_a_one_stop_field_scroll_in_one_region(self, make):
        """Text and field alike: ↑ on the field reads the text above it."""
        view = build_box(Dialog("T", "Pick:", [ButtonConfig("OK")], fields=[make()]))
        regions = [c for c in walk(to_container(view.widget)) if isinstance(c, ScrollRegion)]
        assert regions == [view.region]
        assert not view.text_only

    def test_the_view_keeps_the_max_height(self):
        assert build_box(Dialog("T", "B", [ButtonConfig("OK")], max_height=7)).max_height == 7

    def test_a_width_never_makes_the_box_narrower_than_its_buttons(self):
        """Two 12-column buttons, a column between them, and the frame."""
        view = build_box(Dialog("T", "B", [ButtonConfig("Delete"), ButtonConfig("Cancel")], width=14))
        assert to_container(view.widget).preferred_width(80).preferred == 12 + 1 + 12 + 2
        wide = build_box(Dialog("T", "B", [ButtonConfig("OK")], width=40))
        assert to_container(wide.widget).preferred_width(80).preferred == 40

    def test_full_width_takes_all_the_columns_there_are(self):
        view = build_box(Dialog("T", "B", [ButtonConfig("OK")], width="full"))
        assert to_container(view.widget).preferred_width(80).preferred >= 80


class TestBoxPresenter:
    @staticmethod
    def _presenter() -> BoxPresenter:
        session = MagicMock()
        session.app.layout.container = Window()
        return BoxPresenter(session)

    def test_install_wraps_the_layout_once(self):
        presenter = self._presenter()
        presenter.install()
        presenter.install()
        root = presenter._session.app.layout.container
        assert isinstance(root, FloatContainer)
        assert not isinstance(root.content, FloatContainer)

    @staticmethod
    def _long(**kwargs) -> Dialog:
        return Dialog("T", "\n".join(f"line {i}" for i in range(30)), [ButtonConfig("OK")], **kwargs)

    def test_open_sets_the_view_and_close_clears_it(self):
        presenter = self._presenter()
        view = presenter.open(Dialog("T", "B", [ButtonConfig("OK")]))
        assert presenter.view is view
        presenter.close()
        assert presenter.view is None
        assert presenter.rows(80, 24) == 0

    def test_rows_fit_the_terminal_less_the_prompts_rows(self):
        presenter = self._presenter()
        presenter.open(self._long())
        assert presenter.rows(80, 24) == 24 - TERMINAL_BUFFER_ROWS

    def test_rows_stop_at_max_height(self):
        presenter = self._presenter()
        presenter.open(self._long(max_height=12))
        assert presenter.rows(80, 24) == 12

    def test_a_short_dialog_takes_its_own_rows(self):
        presenter = self._presenter()
        view = presenter.open(Dialog("T", "B", [ButtonConfig("OK")], max_height=12))
        own = to_container(view.widget).preferred_height(80, 24).preferred
        assert own < 12
        assert presenter.rows(80, 24) == own

    def test_rows_never_go_below_what_the_frame_and_one_body_row_need(self):
        presenter = self._presenter()
        view = presenter.open(self._long(max_height=2))
        smallest = to_container(view.widget).preferred_height(80, 24).min
        assert presenter.rows(80, 24) == smallest > 2


class TestBoxTooSmall:
    @staticmethod
    def _open() -> tuple[BoxPresenter, Dialog]:
        session = MagicMock()
        session.app.layout.container = Window()
        presenter = BoxPresenter(session)
        dialog = Dialog("Delete files?", "Gone.", [ButtonConfig("Yes"), ButtonConfig("No")])
        presenter.open(dialog)
        return presenter, dialog

    def test_rows_are_the_notices_while_the_box_is_too_narrow(self):
        presenter, _ = self._open()
        box = presenter.rows(80, 24)
        assert box > 3
        # The notice, wrapped to 10 columns inside its frame: 5 lines and 2 borders.
        assert presenter.rows(12, 24) == 7
        assert presenter.rows(80, 24) == box

    def test_rows_are_the_notices_while_the_box_is_too_short(self):
        presenter, _ = self._open()
        assert presenter.rows(80, 3) == 3
        assert presenter.rows(80, 24) > 3

    def test_a_box_exactly_as_wide_as_it_needs_is_drawn(self):
        presenter, _ = self._open()
        needs_width, needs_rows = presenter._smallest(80, 24)
        # The widest button, 12 columns, in the frame: the buttons wrap onto
        # rows down to that.
        assert needs_width == 14
        assert presenter._notice(needs_width, 24) is None
        assert presenter._notice(needs_width - 1, 24) is not None

    def test_a_box_exactly_as_tall_as_it_needs_is_drawn(self):
        presenter, _ = self._open()
        needs_width, needs_rows = presenter._smallest(80, 24)
        assert needs_rows == 4
        assert presenter._notice(80, needs_rows) is None
        assert presenter._notice(80, needs_rows - 1) is not None
        assert presenter.rows(80, needs_rows) == needs_rows
        assert presenter.rows(80, needs_rows - 1) == needs_rows - 1


class TestBoxRoom:
    """The box sits over its reserved rows, capped to the rows they got,
    while those are at least its smallest height; fewer center it."""

    @staticmethod
    def _open(rows_got: int) -> tuple[BoxPresenter, Window, int]:
        """A presenter with a dialog open over a room that got ``rows_got``
        rows; the room, and the dialog's smallest height."""
        session = MagicMock()
        session.app.layout.container = Window()
        room = Window()
        session._box_room.return_value = (room, rows_got)
        presenter = BoxPresenter(session)
        presenter.open(Dialog("Delete files?", "Gone.", [ButtonConfig("Yes"), ButtonConfig("No")]))
        size = DummyOutput().get_size()
        return presenter, room, presenter._smallest(size.columns, size.rows)[1]

    def test_its_smallest_height_is_enough(self):
        _, _, least = self._open(0)
        presenter, room, _ = self._open(least)
        assert presenter._float.attach_to_window is room and presenter._float.ycursor
        assert presenter._cap(80) == least

    def test_fewer_rows_center_it(self):
        _, _, least = self._open(0)
        presenter, _, _ = self._open(least - 1)
        assert presenter._float.attach_to_window is None and not presenter._float.ycursor
        size = DummyOutput().get_size()
        assert presenter._cap(80) == presenter.rows(size.columns, size.rows)

    def test_one_draw_gets_one_answer(self):
        """Asked for its anchor, its cursor flag and its cap in one draw,
        the box answers alike, even if the terminal's size changes between."""
        _, _, least = self._open(0)
        presenter, room, _ = self._open(least)
        assert presenter._float.attach_to_window is room
        presenter._least_rows = lambda width, max_rows: least + 1  # the size changed mid-draw
        assert presenter._float.ycursor and presenter._float.attach_to_window is room


class TestSmallestIsMeasuredOncePerDraw:
    @staticmethod
    def _counting() -> tuple[BoxPresenter, list]:
        session = MagicMock()
        session.app.layout.container = Window()
        presenter = BoxPresenter(session)
        presenter.open(Dialog("T", "B", [ButtonConfig("OK")]))
        calls: list = []
        measure = presenter._measure_smallest
        presenter._measure_smallest = lambda w, r: (calls.append((w, r)), measure(w, r))[1]
        return presenter, calls

    def test_repeated_questions_in_one_render_measure_once(self):
        presenter, calls = self._counting()
        for _ in range(3):
            presenter.rows(80, 24)
        assert calls == [(80, 24)]

    def test_another_terminal_size_measures_again(self):
        presenter, calls = self._counting()
        presenter.rows(80, 24)
        presenter.rows(40, 24)
        presenter.rows(40, 10)
        assert calls == [(80, 24), (40, 24), (40, 10)]


class TestStyledButtonFocus:
    """A ButtonConfig's style colors its button in both states, and focus
    swaps those colors (reverse video), as the terminal theme does for
    every button. In dark and light, a focused "fg:ansired" button was red
    on the accent blue, about 1.2:1, unreadable just as Enter would press
    it; a style with a background hid focus but for the bold."""

    @staticmethod
    def _attrs(session, text: str):  # type: ignore[no-untyped-def]
        """The attributes the first cell of ``text`` on screen is drawn with."""
        from prompt_toolkit.styles import default_ui_style, merge_styles

        from tests.test_end_to_end import screen_rows

        screen = session.app.renderer.last_rendered_screen
        for y, row in enumerate(screen_rows(session)):
            if text in row:
                x = row.index(text)
                style = screen.data_buffer[y][x].style
                return merge_styles([default_ui_style(), session._style]).get_attrs_for_style_str(style)
        raise AssertionError(f"{text!r} isn't on screen")

    @pytest.mark.parametrize("theme", ["dark", "light", "terminal"])
    @pytest.mark.parametrize("style,color,bgcolor", [
        ("fg:ansired", "ansired", None),
        ("bg:ansiyellow fg:ansiblack", "ansiblack", "ansiyellow"),
    ], ids=["foreground", "both"])
    async def test_focus_swaps_the_styles_colors(self, theme, style, color, bgcolor):
        from tests.test_end_to_end import LEFT, piped_session, run_with, wait_until

        with piped_session(rows=20, theme=theme) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                dialog = Dialog("T", "B", [
                    ButtonConfig("Delete", result=1, style=style),
                    ButtonConfig("Keep", result=2, focused=True),
                ])
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: "Keep" in "".join(_rows(session)))
                plain = self._attrs(session, "Delete")
                assert (plain.color, plain.reverse) == (color, False)
                if bgcolor:
                    assert plain.bgcolor == bgcolor
                inp.send_text(LEFT)
                await wait_until(lambda: self._attrs(session, "Delete").reverse is True)
                focused = self._attrs(session, "Delete")
                # The style's own colors, swapped: none of the theme's accent.
                assert (focused.color, focused.bgcolor) == (plain.color, plain.bgcolor)
                dialog.cancel()
                await shown

            await run_with(session, lambda text: None, script)

    @pytest.mark.parametrize("theme", ["dark", "terminal"])
    async def test_a_reversed_style_shows_focus_by_turning_it_off(self, theme):
        """Reverse twice is reverse: a "reverse" button looked the same
        focused or not."""
        from tests.test_end_to_end import LEFT, piped_session, run_with, wait_until

        with piped_session(rows=20, theme=theme) as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                dialog = Dialog("T", "B", [
                    ButtonConfig("Delete", result=1, style="bold reverse"),
                    ButtonConfig("Keep", result=2, focused=True),
                ])
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: "Keep" in "".join(_rows(session)))
                assert self._attrs(session, "Delete").reverse is True
                inp.send_text(LEFT)
                await wait_until(lambda: self._attrs(session, "Delete").reverse is False)
                dialog.cancel()
                await shown

            await run_with(session, lambda text: None, script)

    @staticmethod
    def _reversed_cells(session, label: str) -> list[bool]:  # type: ignore[no-untyped-def]
        """Whether each cell of the button showing ``label``, "<" to ">", is
        drawn reversed."""
        from prompt_toolkit.styles import default_ui_style, merge_styles

        screen = session.app.renderer.last_rendered_screen
        style = merge_styles([default_ui_style(), session._style])
        for y, row in enumerate(_rows(session)):
            if label in row:
                x = row.index(label)
                left, right = row.rindex("<", 0, x), row.index(">", x)
                return [
                    bool(style.get_attrs_for_style_str(screen.data_buffer[y][i].style).reverse)
                    for i in range(left, right + 1)
                ]
        raise AssertionError(f"{label!r} isn't on screen")

    @pytest.mark.parametrize("style", [
        "reverse", "noreverse reverse", "reverse noreverse", "reverse noreverse reverse", "bold",
    ])
    async def test_focus_flips_reverse_on_every_cell_whichever_of_them_the_style_ends_with(self, style):
        """prompt_toolkit applies the last of "reverse" and "noreverse":
        "reverse noreverse reverse" is reversed, and showed no focus."""
        from tests.test_end_to_end import LEFT, piped_session, run_with, wait_until

        with piped_session(rows=20, theme="dark") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                dialog = Dialog("T", "B", [
                    ButtonConfig("Delete", result=1, style=style),
                    ButtonConfig("Keep", result=2, focused=True),
                ])
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: "Keep" in "".join(_rows(session)))
                plain = self._reversed_cells(session, "Delete")
                inp.send_text(LEFT)
                for _ in range(100):  # up to 1 s for focus to show: hidden, it never does
                    if self._reversed_cells(session, "Delete") != plain:
                        break
                    await asyncio.sleep(0.01)
                focused = self._reversed_cells(session, "Delete")
                assert all(a != b for a, b in zip(plain, focused, strict=True)), (plain, focused)
                dialog.cancel()
                await shown

            await run_with(session, lambda text: None, script)

    async def test_an_unstyled_focused_button_keeps_the_accent(self):
        from tests.test_end_to_end import piped_session, run_with, wait_until

        with piped_session(rows=20, theme="dark") as (session, inp):

            async def script(run: asyncio.Task[None]) -> None:
                dialog = Dialog("T", "B", [ButtonConfig("Keep", result=2, focused=True)])
                shown = asyncio.ensure_future(session.show_dialog(dialog))
                await wait_until(lambda: "Keep" in "".join(_rows(session)))
                attrs = self._attrs(session, "Keep")
                assert (attrs.color, attrs.bgcolor) == ("ffffff", session.styles.color_accent_button.lstrip("#"))
                dialog.cancel()
                await shown

            await run_with(session, lambda text: None, script)


def _rows(session) -> list[str]:  # type: ignore[no-untyped-def]
    from tests.test_end_to_end import screen_rows

    return screen_rows(session)

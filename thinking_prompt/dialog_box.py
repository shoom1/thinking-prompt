"""
Box presentation of dialogs: prompt_toolkit's framed Dialog widget, floating
over the session's layout.

DialogManager decides when a dialog opens and closes; this module decides how
a box dialog looks, where it floats and how tall it is.
"""
from __future__ import annotations

import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.formatted_text.base import OneStyleAndTextTuple
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.layout import (
    ConditionalContainer,
    Container,
    DynamicContainer,
    Float,
    FloatContainer,
    FormattedTextControl,
    HorizontalAlign,
    HSplit,
    VSplit,
    Window,
    to_container,
)
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.layout import walk
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Box, Button, Frame, Label
from prompt_toolkit.widgets import Dialog as _DialogWidget

from ._text import cut
from .dialog_scroll import AtMost, ScrollRegion, dialog_cap, focusable_windows
from .rows import RowControl

if TYPE_CHECKING:
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition

    from .dialog import Dialog
    from .session import ThinkingPromptSession


@dataclass
class BoxView:
    """A built box dialog.

    Attributes:
        widget: prompt_toolkit's Dialog widget.
        buttons: Its Button widgets, one per ButtonConfig, in order.
        focused_button: The first ``ButtonConfig(focused=True)`` button, if any.
        max_height: The dialog's max_height (None: the terminal's).
        region: The body's region: text and fields scroll in it as one.
        text_only: Nothing in the body takes the cursor (a text body): ↑↓ scroll it.
        floats: Floats the body needs over the whole screen (Dialog._screen_floats), drawn over the box.
        start: Where the body's cursor starts when no button asks for focus (a radio list's picked option).
        inside: What the frame holds: the padded body and the buttons under it.
    """

    widget: _DialogWidget
    buttons: list[_Button]
    focused_button: _Button | None = None
    max_height: int | None = None
    region: ScrollRegion | None = None
    text_only: bool = False
    floats: list[Float] = field(default_factory=list)
    start: Container | None = None
    inside: Container | None = None

    @property
    def initial_focus(self) -> Container | None:
        """What to focus when the dialog opens: a ButtonConfig(focused=True)
        button, else where the body's cursor starts; None: the widget's first
        focusable window (a button)."""
        if self.focused_button is not None:
            return self.focused_button.window
        return self.start


def build_box(dialog: Dialog) -> BoxView:
    """Build prompt_toolkit's Dialog widget for ``dialog``.

    The body, text and fields alike, sits in one ScrollRegion, which is
    scrolled when the dialog is capped (BoxPresenter._cap): it follows the
    cursor, and ↑↓ read what's around the fields (RowNavigator.step) and
    widgets (ScrollRegion.scrolls_past), as they scroll a text body. A body
    that is nothing but one window of another kind taking the cursor (a
    RadioList, a TextArea) scrolls itself, squeezed.
    """
    content, start = dialog._content()
    if content is None:
        # No fields and an empty text body: one blank row, as ever.
        content = to_container(Label(text=""))
    stops = focusable_windows(content)
    body: Container = content
    region: ScrollRegion | None = None
    # Nothing else in the body: with text around the window, the text
    # would be squeezed off with nothing to scroll it.
    windows = [w for w in walk(content) if isinstance(w, Window)]
    scrolls_itself = (
        len(stops) == 1 and windows == stops and not isinstance(windows[0].content, RowControl)
    )
    if not scrolls_itself:

        def at_first_stop() -> bool:
            # Back at the first stop, the region scrolls to its top: rows
            # above that stop (a check list's text) show again.
            first = focusable_windows(content)[:1]
            return bool(first) and get_app().layout.has_focus(first[0])

        region = ScrollRegion(content, at_first_stop, scrollbar=True, fill_width=True)
        body = region
    elif to_container(body).preferred_width(1000).max_specified:
        # A lone widget with a capped width (a Button's) keeps it, and a
        # blank rest of the row fills the box: its width would cap the
        # body's, and a box given a wider width would draw its right border
        # at the body's edge, mid-box. (The region reports no maximum for
        # it.) One without a cap (a TextArea) fills the box itself.
        body = VSplit([body, Window()])

    # Each ButtonConfig's style and focused flag apply however the dialog was made.
    buttons: list[_Button] = []
    focused: _Button | None = None
    for cfg in dialog._button_configs():
        button = _Button(cfg.text, dialog._click_handler(cfg), style=cfg.style)
        if cfg.focused and focused is None:
            focused = button
        buttons.append(button)
    # Tab / Shift+Tab from a button enter a field at its start (a radio
    # list's pick), not at its row nearest the buttons. On each button's own
    # control, so they win over the dialog widget's keys.
    tabs = dialog._form.button_tab_bindings()
    for button in buttons:
        own = button.control.key_bindings
        button.control.key_bindings = tabs if own is None else merge_key_bindings([own, tabs])

    # The buttons go under the body as prompt_toolkit's Dialog puts them,
    # but in rows of our own (_ButtonRows): its one row can't wrap. So the
    # widget gets no buttons, and the body as its Dialog pads it.
    frame_body: Container = body
    if buttons:
        frame_body = HSplit([
            Box(body=body, padding=Dimension(preferred=1, max=1), padding_bottom=0),
            _ButtonRows(buttons),
        ])
    widget = _DialogWidget(
        title=dialog.title,
        body=frame_body,
        # A box given a width keeps its buttons on one row when the terminal
        # has the columns for it.
        width=_width_dimension(dialog.width, _one_row(buttons) + 2),
        with_background=False,  # Use styled dialog, no light overlay
    )
    return BoxView(
        widget=widget,
        buttons=buttons,
        focused_button=focused,
        max_height=dialog.max_height,
        region=region,
        text_only=not stops,
        floats=dialog._screen_floats(),
        start=start,
        inside=frame_body,
    )


def _width_dimension(width: int | Literal["full"] | None, least: int) -> Dimension | None:
    """None = sized to the content, "full" = as wide as possible, a number
    = the preferred width, at least ``least``."""
    if width is None:
        return None
    if width == "full":
        # As wide as the screen lets it: a large preferred width, no maximum.
        return Dimension(preferred=9999)
    # Preferred width (allows shrinking if terminal is smaller)
    return Dimension(preferred=max(width, least))


# prompt_toolkit's button width: the least a box's button takes.
_LEAST_BUTTON = 12


def _one_row(buttons: list[_Button]) -> int:
    """The columns ``buttons`` take side by side, each as wide as its label
    needs, a column between."""
    return sum(b.natural for b in buttons) + max(len(buttons) - 1, 0)


class _Button(Button):
    """A box dialog's button: as wide as its label needs (prompt_toolkit's
    12 columns at least), but no wider than the room it's given (fit()),
    its label then cut with "…"; the label centred by its columns. (3.0.36
    centred it by its characters, so wide characters overflowed it.)
    ``style`` (a ButtonConfig's) colors the button in both states, on its
    window and on its label and arrows (whose classes the theme's button
    rule paints), and focus swaps those colors (reverse video): the
    theme's focused colors would sit under the style's (a red label on
    the accent blue), or behind a style's background, hiding focus."""

    def __init__(self, text: str, handler: Callable[[], None], style: str = "") -> None:
        # The width its label needs; ``width`` is what it's drawn at.
        self.natural = max(_LEAST_BUTTON, get_cwidth(text) + 4)
        super().__init__(text=text, handler=handler, width=self.natural)
        self.window.width = lambda: self.width
        self._style = style
        if style:
            self.window.style = lambda: f"class:button {style}{self._focus()}"

    def _focus(self) -> str:
        """What a styled button adds to its style while it has focus: its
        colors swapped, so a style that's reversed already turns it off."""
        if not get_app().layout.has_focus(self):
            return ""
        # The last of "reverse" and "noreverse" decides, as prompt_toolkit
        # reads a style.
        flips = [word for word in self._style.split() if word in ("reverse", "noreverse")]
        return " noreverse" if flips[-1:] == ["reverse"] else " reverse"

    def fit(self, columns: int) -> None:
        """Draw it at most ``columns`` wide (12 at least)."""
        self.width = max(_LEAST_BUTTON, min(self.natural, columns))

    def _get_text_fragments(self) -> StyleAndTextTuples:
        inner = self.width - get_cwidth(self.left_symbol) - get_cwidth(self.right_symbol)
        # A space either side of a label that's cut, as of one that isn't.
        label = cut(self.text, inner - 2)
        pad = max(0, inner - get_cwidth(label))
        label = " " * (pad // 2) + label + " " * (pad - pad // 2)
        # prompt_toolkit's: the left arrow, the cursor's place, the label
        # (its style, its text, the click handler), the right arrow. If a
        # release draws it otherwise, its own label stands.
        fragments = super()._get_text_fragments()
        if len(fragments) == 4 and "button.text" in fragments[2][0]:
            fragments[2] = cast(OneStyleAndTextTuple, (fragments[2][0], label, *fragments[2][2:]))
        if self._style:
            style = f"{self._style}{self._focus()}"
            fragments = [
                cast(OneStyleAndTextTuple, (f"{f[0]} {style}", *f[1:])) if f[1] else f
                for f in fragments
            ]
        return fragments


class _ButtonRows(Container):
    """A box dialog's buttons, under its body: one centred row while they
    fit, as prompt_toolkit's Dialog draws them; else as many rows as they
    need, filled in order, each centred. A blank row above and below while
    there's room. ←→ go through them in order, across rows."""

    def __init__(self, buttons: list[_Button]) -> None:
        self.buttons = buttons
        # One layout per way of breaking the buttons into rows.
        self._layouts: dict[tuple[int, ...], Container] = {}
        self._shown = self._layout(_one_row(buttons))
        self._key_bindings = self._arrows()

    def _room(self, width: int) -> int:
        """The columns a row has in a ``width``-column inside. Wrapped,
        each row keeps a column from either border, as the body's text
        does (one row flush against both, over centred rows, looks off),
        while that leaves a button its 12."""
        if _one_row(self.buttons) > width and width - 2 >= _LEAST_BUTTON:
            return width - 2
        return width

    def _starts(self, room: int) -> tuple[int, ...]:
        """Where each row starts, in rows of ``room`` columns. A button
        wider than that has a row of its own, cut to it."""
        starts: list[int] = []
        used = 0
        for i, button in enumerate(self.buttons):
            if not starts or used + 1 + button.natural > room:
                starts.append(i)
                used = button.natural
            else:
                used += 1 + button.natural
        return tuple(starts)

    def _layout(self, width: int) -> Container:
        room = self._room(width)
        for button in self.buttons:
            button.fit(room)
        starts = self._starts(room)
        layout = self._layouts.get(starts)
        if layout is None:
            ends = [*starts[1:], len(self.buttons)]
            rows = [
                VSplit(self.buttons[start:end], padding=1, align=HorizontalAlign.CENTER)
                for start, end in zip(starts, ends, strict=True)
            ]
            blank = Dimension(min=0, preferred=1, max=1)
            layout = HSplit([Window(height=blank), *rows, Window(height=blank)])
            self._layouts[starts] = layout
        return layout

    def _arrows(self) -> KeyBindings:
        def focused() -> int:
            """The focused button's index; -1 when none is, or the buttons
            weren't drawn (a "too small" notice in the box's place): moving
            then would change what Enter presses, unseen."""
            layout = get_app().layout
            for i, button in enumerate(self.buttons):
                if layout.has_focus(button):
                    return i if button.window in layout.visible_windows else -1
            return -1

        kb = KeyBindings()

        @kb.add("left", filter=Condition(lambda: focused() > 0))
        def previous(event: Any) -> None:
            event.app.layout.focus(self.buttons[focused() - 1])

        @kb.add("right", filter=Condition(lambda: 0 <= focused() < len(self.buttons) - 1))
        def next_(event: Any) -> None:
            event.app.layout.focus(self.buttons[focused() + 1])

        return kb

    def reset(self) -> None:
        for layout in self._layouts.values():
            layout.reset()

    def preferred_width(self, max_available_width: int) -> Dimension:
        # As narrow as a button at its least, one per row, labels cut.
        return Dimension(min=_LEAST_BUTTON, preferred=_one_row(self.buttons))

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return self._layout(width).preferred_height(width, max_available_height)

    def write_to_screen(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
        z_index: int | None,
    ) -> None:
        self._shown = self._layout(write_position.width)
        self._shown.write_to_screen(
            screen, mouse_handlers, write_position, parent_style, erase_bg, z_index
        )

    def get_children(self) -> list[Container]:
        # The rows as last drawn: the parent links of the buttons that keys
        # follow to the bindings (all buttons are in every layout).
        return [self._shown]

    def get_key_bindings(self) -> KeyBindings:
        return self._key_bindings

    def is_modal(self) -> bool:
        return False


class _BoxOrNotice(Container):
    """``box`` (the capped dialog widget), or a notice in its place while the
    terminal is too small for it.

    The box stays among the children, so its windows keep their focus and
    key bindings; only its drawing is replaced. ``notice`` gives the
    notice's container, or None when the box fits: asked on each size
    question and draw, so the terminal growing brings the box back.
    """

    def __init__(self, box: Container, notice: Callable[[], Container | None]) -> None:
        self.box = box
        self.notice = notice

    def _shown(self) -> Container:
        return self.notice() or self.box

    def reset(self) -> None:
        self.box.reset()

    def preferred_width(self, max_available_width: int) -> Dimension:
        return self._shown().preferred_width(max_available_width)

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return self._shown().preferred_height(width, max_available_height)

    def write_to_screen(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
        z_index: int | None,
    ) -> None:
        self._shown().write_to_screen(
            screen, mouse_handlers, write_position, parent_style, erase_bg, z_index
        )

    def get_children(self) -> list[Container]:
        return [self.box]


class _BoxFloat(Float):
    """The box's float: anchored to the window that holds its reserved
    rows, where an inline dialog would be, or centered over the drawn area.

    ``room`` gives that window while the box sits over it (None when it
    isn't drawn, or got fewer rows than the box's smallest size: the box
    centers then). Asked on each draw. The anchor is the window's top-left,
    so with ``ycursor`` and ``allow_cover_cursor`` the box's top border
    lands on its first row.
    """

    def __init__(self, room: Callable[[], Window | None], **kwargs: Any) -> None:
        self._room = room
        super().__init__(**kwargs)

    # Float assigns these in __init__; here they are worked out when read.
    @property
    def attach_to_window(self) -> Window | None:
        return self._room()

    @attach_to_window.setter
    def attach_to_window(self, value: Any) -> None:
        pass

    @property
    def ycursor(self) -> bool:
        return self._room() is not None

    @ycursor.setter
    def ycursor(self, value: bool) -> None:
        pass


class BoxPresenter:
    """Floats box dialogs over the session's layout."""

    def __init__(self, session: ThinkingPromptSession) -> None:
        self._session = session
        self.view: BoxView | None = None
        # The open dialog's widget, no taller than _cap(): the float takes
        # its content's height.
        self._capped: Container = Window()
        self._title = ""
        self._escapable = True
        self._float = _BoxFloat(
            self._room_window,
            content=ConditionalContainer(
                content=DynamicContainer(lambda: self._capped),
                # Left out of the app's last frame: nobody can answer it then.
                filter=Condition(lambda: self.view is not None) & ~is_done,
            ),
            allow_cover_cursor=True,
        )
        self._installed = False
        self._root: FloatContainer | None = None
        # _smallest's last answer and the question it answered: asked several
        # times per draw, and measuring the whole body each time is slow.
        self._smallest_memo: tuple[tuple[int, int, int], tuple[int, int]] | None = None
        # _room's last decision and the (render, room rows) it was for: the
        # float asks for its anchor, its cursor flag and its cap in one
        # draw, and must get one answer, even if the terminal is resized
        # meanwhile.
        self._room_memo: tuple[tuple[int, int], bool] | None = None

    def install(self) -> None:
        """Wrap the session's layout container in a FloatContainer (once)."""
        if self._installed:
            return
        layout = self._session.app.layout
        self._root = FloatContainer(content=layout.container, floats=[self._float])
        layout.container = self._root
        self._installed = True

    @property
    def root(self) -> FloatContainer:
        """The float layer install() put over the session's layout, the whole
        screen: box dialogs float on it, and so do an open dialog's own
        floats (a dropdown's menu), box or inline."""
        assert self._root is not None  # install() ran
        return self._root

    def open(self, dialog: Dialog) -> BoxView:
        """Build ``dialog`` and float it over its reserved rows (_BoxFloat)."""
        view = build_box(dialog)
        self.view = view
        self._title = dialog.title
        self._escapable = dialog.escapable
        self._smallest_memo = None
        self._room_memo = None
        self._capped = _BoxOrNotice(
            AtMost(to_container(view.widget), self._cap), self._notice_in_app
        )
        # The body's own floats go on the root, over the whole screen, after
        # the box's so they draw over it. Hidden with the box: a notice
        # leaves them no row to attach to.
        if view.floats:
            boxed = Condition(lambda: self._notice_in_app() is None)
            for fl in view.floats:
                fl.content = ConditionalContainer(fl.content, filter=boxed)
            self.root.floats.extend(view.floats)
        return view

    def close(self) -> None:
        if self.view is not None:
            for fl in self.view.floats:
                self.root.floats.remove(fl)
        self.view = None
        self._smallest_memo = None
        self._room_memo = None
        self._capped = Window()

    def rows(self, width: int, max_rows: int) -> int:
        """Rows the open dialog takes in a ``width``-column, ``max_rows``-row
        terminal: its content's, capped by its max_height and the terminal
        (dialog_cap), but never fewer than its frame, buttons and one body
        row need. 0 when none is open."""
        if self.view is None:
            return 0
        notice = self._notice(width, max_rows)
        if notice is not None:
            return min(self._notice_rows(notice, width), max_rows)
        widget = to_container(self.view.widget)
        dialog_width = min(widget.preferred_width(width).preferred, width)
        wanted = widget.preferred_height(dialog_width, max_rows)
        cap = dialog_cap(self.view.max_height, max_rows)
        return max(wanted.min, min(wanted.preferred, cap))

    def _smallest(self, width: int, max_rows: int) -> tuple[int, int]:
        """The open dialog's smallest size (columns, rows): its frame, buttons
        row and one body row. Measured once per draw: the answer is kept
        for the same terminal size and render, so a resize or a new render
        (after a content change) measures again."""
        assert self.view is not None
        key = (width, max_rows, get_app().render_counter)
        if self._smallest_memo is not None and self._smallest_memo[0] == key:
            return self._smallest_memo[1]
        smallest = self._measure_smallest(width, max_rows)
        self._smallest_memo = (key, smallest)
        return smallest

    def _measure_smallest(self, width: int, max_rows: int) -> tuple[int, int]:
        assert self.view is not None
        widget = to_container(self.view.widget)
        # A box given a width reports no minimum for it, so the width comes
        # from what it holds (the body's widest fixed widget, the widest
        # button), inside the frame.
        inside = self.view.inside
        least = 0 if inside is None else to_container(inside).preferred_width(width).min
        needs_width = max(widget.preferred_width(width).min, least + 2)
        # Height at the width the box would get: below its minimum width the
        # box collapses, and reports a frame's two rows and no more.
        box_width = min(widget.preferred_width(width).preferred, max(width, needs_width))
        return needs_width, widget.preferred_height(box_width, max_rows).min

    def _notice(self, width: int, max_rows: int) -> Container | None:
        """The notice to draw in a ``width``-column, ``max_rows``-row terminal
        if the open dialog's smallest size doesn't fit it, else None."""
        if self.view is None:
            return None
        needs_width, needs_rows = self._smallest(width, max_rows)
        if needs_width <= width and needs_rows <= max_rows:
            return None
        text = f"Terminal too small: needs {needs_width}\u00d7{needs_rows}"
        if self._escapable:
            text += " \u00b7 Esc cancels"
        # Wrapped at spaces to the frame's inside; a longer word is cut.
        lines = textwrap.wrap(text, max(width - 2, 1))
        return to_container(Frame(
            Window(FormattedTextControl("\n".join(lines)), dont_extend_height=True),
            title=self._title,
            style="class:dialog.body",
        ))

    def _notice_in_app(self) -> Container | None:
        size = get_app().output.get_size()
        return self._notice(size.columns, size.rows)

    @staticmethod
    def _notice_rows(notice: Container, width: int) -> int:
        """The notice's rows in a ``width``-column terminal."""
        notice_width = min(notice.preferred_width(width).preferred, width)
        return notice.preferred_height(notice_width, 1000).preferred

    def _cap(self, width: int) -> int:
        """The open dialog's rows in the app's terminal: rows(), as the
        session reserves them, or fewer, the rows its room got when the rest
        of the layout took some (a thinking box, a longer prompt): what
        doesn't fit scrolls. (``width``, the float's, is the dialog's own.)"""
        size = get_app().output.get_size()
        rows = self.rows(size.columns, size.rows)
        room = self._room()
        return rows if room is None else min(rows, room[1])

    def _room(self) -> tuple[Window, int] | None:
        """The window holding the box's reserved rows and the rows it got in
        this render, if they are at least the box's smallest height (the
        box sits over them); else None, and the box centers."""
        room = self._session._box_room()
        if room is None or self.view is None:
            return None
        key = (get_app().render_counter, room[1])
        if self._room_memo is None or self._room_memo[0] != key:
            size = get_app().output.get_size()
            self._room_memo = (key, room[1] >= self._least_rows(size.columns, size.rows))
        return room if self._room_memo[1] else None

    def _room_window(self) -> Window | None:
        room = self._room()
        return None if room is None else room[0]

    def _least_rows(self, width: int, max_rows: int) -> int:
        """The fewest rows the open dialog can show in: its frame, buttons
        and one body row, or the notice drawn in its place."""
        notice = self._notice(width, max_rows)
        if notice is not None:
            return min(self._notice_rows(notice, width), max_rows)
        return self._smallest(width, max_rows)[1]

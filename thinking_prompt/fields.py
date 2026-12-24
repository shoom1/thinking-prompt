"""
Form fields for dialogs (Dialog.fields): the Field classes that describe
them and the row controls that draw and edit them.

Up/Down move between rows, Left/Right or Space change a value, Enter edits
text in place or opens a dropdown's menu, Escape ends an edit.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Sequence
from dataclasses import KW_ONLY, dataclass
from typing import Any, ClassVar, Generic, Literal, TypeVar

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import KeyBindingsBase
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    BufferControl,
    ConditionalContainer,
    Container,
    DynamicContainer,
    Float,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.processors import PasswordProcessor
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Frame

from ._text import cut
from .rows import MARKER, NO_MARKER, OptionGroup, RowControl, RowNavigator, has_focus
from .types import Placement, check_count, check_flag


@dataclass(frozen=True)
class Field(ABC):
    """A dialog's form field (Dialog.fields). Frozen: a list of fields can be
    shared by many dialogs (a class attribute), each keeping its own values.
    A field's ``options`` (and a checklist's ``default``) are kept as a
    tuple of its own, so a list passed in can change without reaching it.

    Attributes:
        key: The field's key in Dialog.values; unique within its dialog.
        label: Shown on the field's row. A check, radio or choice list
            with no label and no description shows just its options.
        description: Shown under the label (optional).
        default: The field's starting value.

    ``key`` and ``label`` can be passed by position; the rest by name.
    """
    key: str
    label: str
    _: KW_ONLY
    description: str = ""
    default: Any = None

    def __post_init__(self) -> None:
        for name in ("key", "label", "description"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise ValueError(f"{_owner(self)}: {name} must be a str, got {value!r}")


@dataclass(frozen=True, kw_only=True)
class SelectField(Field):
    """One of ``options``, stepped through in place with ←/→ (``◀ medium ▶``)."""
    options: Sequence[str]
    default: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _own_options(self, self.options)


@dataclass(frozen=True, kw_only=True)
class DropdownField(Field):
    """One of ``options``: Enter (or Space) opens a menu of them under the
    row, in a box and inline alike. ``height``: the menu's rows; ``width``:
    its columns (None: the widest option's, at most ``max_width``)."""
    options: Sequence[str]
    default: str | None = None
    height: int = 4
    width: int | None = 15
    max_width: int | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _own_options(self, self.options)
        _check_size(self, "height", self.height)
        _check_size(self, "width", self.width, optional=True)
        _check_size(self, "max_width", self.max_width, optional=True)


@dataclass(frozen=True, kw_only=True)
class CheckboxField(Field):
    """True or false, toggled with Space, Enter or ←/→."""
    default: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        check_flag(f"{_owner(self)}: default", self.default)


@dataclass(frozen=True, kw_only=True)
class TextField(Field):
    """Free text, edited in place with Enter; ``password`` shows it as dots.
    ``width``: the edit field's columns."""
    default: str = ""
    password: bool = False
    width: int = 15

    def __post_init__(self) -> None:
        super().__post_init__()
        check_flag(f"{_owner(self)}: password", self.password)
        _check_size(self, "width", self.width)


@dataclass(frozen=True, kw_only=True)
class ChecklistField(Field):
    """Any number of options, one per line; the value is the checked ones, in option order."""
    options: Sequence[str]
    default: Sequence[str] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        options = _own_options(self, self.options, single=False)
        object.__setattr__(self, "default", _checked_defaults(_owner(self), self.default, options))


@dataclass(frozen=True, kw_only=True)
class RadioField(Field):
    """One of several options, one per line; with no default nothing is picked."""
    options: Sequence[str]
    default: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _own_options(self, self.options)


@dataclass(frozen=True, kw_only=True)
class ChoiceField(Field):
    """One of ``options``, one per line: a radio list that looks like
    prompt_toolkit's choice(), with no marks. The pick is in the accent
    color (bold); the cursor is the ``❯`` alone, and unlike choice()'s it
    doesn't pick. It starts on ``default`` (the first option without one).
    ↑↓ move the cursor and Space or Enter picks the option under it. As a
    dialog's only field, with nothing in the body taking focus, Enter then
    also presses the dialog's first button (with no buttons, the dialog
    closes with the pick)."""
    options: Sequence[str]
    default: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _own_options(self, self.options)


def _owner(item: Field) -> str:
    """How an error names ``item``: its class and key."""
    return f"{type(item).__name__} {item.key!r}"


def _own_options(item: Field, options: object, single: bool = True) -> tuple[str, ...]:
    """Check ``item``'s ``options`` and keep them as a tuple of its own; with
    ``single``, its default too, None or one of them (a checklist checks
    its own). Raise ValueError naming the field."""
    kept = _checked_options(_owner(item), options)
    object.__setattr__(item, "options", kept)
    if single:
        _check_default(_owner(item), item.default, kept)
    return kept


def _checked_options(owner: str, options: object) -> tuple[str, ...]:
    """``options`` as a tuple: a sequence (a list or a tuple, not a str, a
    set or an iterator: a set's order changes from run to run) of at least
    one str, each once (two rows of one option would be checked together,
    and its value returned twice). Raise ValueError naming ``owner``."""
    if isinstance(options, str) or not isinstance(options, Sequence):
        raise ValueError(f"{owner}: options must be a sequence of str, got {options!r}")
    kept = tuple(options)
    if not kept:
        raise ValueError(f"{owner} needs at least one option")
    seen: set[str] = set()
    for option in kept:
        if not isinstance(option, str):
            raise ValueError(f"{owner}: options must be str, got {option!r}")
        if option in seen:
            raise ValueError(f"{owner}: option {option!r} is listed twice")
        seen.add(option)
    return kept


def _check_default(owner: str, default: object, options: tuple[str, ...]) -> None:
    """A single choice's default is None or one of ``options``."""
    if default is not None and default not in options:
        raise ValueError(f"{owner}: default {default!r} isn't one of its options")


def _checked_defaults(owner: str, default: object, options: tuple[str, ...]) -> tuple[str, ...]:
    """A checklist's default as a tuple: a sequence of ``options`` (a str
    would be taken letter by letter)."""
    if isinstance(default, str) or not isinstance(default, Sequence):
        raise ValueError(
            f"{owner}: default must be a sequence of options (() for none), got {default!r}"
        )
    kept = tuple(default)
    for option in kept:
        if option not in options:
            raise ValueError(f"{owner}: default {option!r} isn't one of its options")
    return kept


def _check_size(item: Field, name: str, value: int | None, optional: bool = False) -> None:
    """A field's size (rows or columns) is an int of at least 1; None too if ``optional``."""
    check_count(f"{_owner(item)}: {name}", value, 1, optional=optional)


T = TypeVar("T", bound=Field)

# Where field values start: "labels" (two columns after the longest label or
# description), "right" (the row's right edge) or a column, the marker included.
AlignValues = Literal["labels", "right"] | int

# The smallest value column: the marker, one label character and a space.
MIN_VALUE_COLUMN = len(MARKER) + 2


def _check_align_values(align: object) -> None:
    if align in ("labels", "right"):
        return
    if isinstance(align, int) and not isinstance(align, bool) and align >= MIN_VALUE_COLUMN:
        return
    raise ValueError(
        f'Dialog align_values must be "labels", "right" or a column of at least '
        f"{MIN_VALUE_COLUMN}, got {align!r}"
    )


@dataclass(frozen=True)
class _ValueColumn:
    """Where a form's values start in a row: at ``least``, or further
    right, as far as ``most``, while a value ``widest`` columns wide still
    fits before the row's last column (_layout_row's edge)."""

    least: int
    most: int = 0
    widest: int = 0

    def at(self, width: int) -> int:
        """The column in a row ``width`` columns wide."""
        return max(self.least, min(self.most, width - 1 - self.widest))


def _justify(text: str, width: int, left: bool) -> str:
    """``text`` padded with spaces to ``width`` terminal columns, after it
    (``left``-justified) or before it."""
    padding = " " * max(0, width - get_cwidth(text))
    return text + padding if left else padding + text


def _columns(fragments: Sequence[tuple[str, str]]) -> int:
    """The terminal columns (style, text) fragments take."""
    return sum(get_cwidth(text) for _, text in fragments)


@dataclass(frozen=True)
class _RowValue:
    """A row's value as ``_layout_row`` takes it: its text, the field it
    normally takes (``left``- or right-justified), and the decoration
    fragments around the field. ``lead`` and ``trail`` are blank padding
    columns (in the value's style) beside it: unlike decoration, they give
    way, down to nothing, before the text is cut."""
    text: str
    style: str
    field: int
    left: bool = True
    before: tuple[tuple[str, str], ...] = ()
    after: tuple[tuple[str, str], ...] = ()
    lead: int = 0
    trail: int = 0

    def columns(self) -> int:
        """The columns the value takes in full: its decoration, padding and
        field, or its text where that is wider."""
        decoration = _columns(self.before) + _columns(self.after)
        return decoration + self.lead + self.trail + max(self.field, get_cwidth(self.text))

    def fragments(self, layout: _RowLayout) -> list[tuple[str, str]]:
        return [
            *self.before,
            (self.style, " " * layout.lead),
            (self.style, layout.text),
            (self.style, " " * layout.trail),
            *self.after,
        ]


@dataclass(frozen=True)
class _RowLayout:
    label: str   # as drawn, cut or not
    column: int  # where the value starts, its decoration included
    field: int   # the field width used
    text: str    # the value text as drawn, padded to the field
    lead: int = 0   # the value's leading padding as drawn
    trail: int = 0  # the trailing padding as drawn


def _layout_row(
    width: int,
    label: str,
    column: int | None,
    value: _RowValue,
    min_field: int | None = None,
) -> _RowLayout:
    """Lay a label/value row out in ``width`` terminal columns.

    The one rule for where a value is drawn, and so for the menu under it
    and the field that edits it. The row gives way in this order:

    1. the value at ``column``, in full, the label cut to keep a space;
    2. the value in full at the right edge (the row's last column but
       one), the label cut to fit before it, down to 3 columns;
    3. the label at 3 columns, the field shrunk to what is left, down to
       ``min_field`` (default: the text's width), then the padding;
    4. the value text cut with "…" to what is left, at least 1 column.

    The decoration stays throughout; the value's blank padding (``lead``,
    ``trail``) is kept while the row has room and shrinks, down to nothing,
    before the text is cut. Past that the row is clipped. A
    ``min_field`` beyond the text (an edited field) is kept by cutting the
    label below 3 columns first.
    """
    marker = get_cwidth(MARKER)
    text_width = get_cwidth(value.text)
    minimum = text_width if min_field is None else min_field
    decoration = _columns(value.before) + _columns(value.after)
    padding = value.lead + value.trail
    edge = width - 1
    keep = min(3, get_cwidth(label))
    full = max(value.field, text_width)

    def laid_out(label: str, start: int, field: int, lead: int = 0, trail: int = 0) -> _RowLayout:
        text = _justify(cut(value.text, field), field, value.left)
        return _RowLayout(label, start, field, text, lead, trail)

    if column is not None and column + value.columns() <= edge:
        return laid_out(cut(label, column - marker - 1), column, full, value.lead, value.trail)
    start = edge - value.columns()
    if start - marker - 1 >= keep:
        return laid_out(cut(label, start - marker - 1), start, full, value.lead, value.trail)
    label = cut(label, keep)
    start = marker + get_cwidth(label) + 1
    if edge - start - decoration < minimum and minimum > text_width:
        label = cut(label, max(1, edge - decoration - minimum - marker - 1))
        start = marker + get_cwidth(label) + 1
    left = edge - start - decoration
    # The padding gives way once the field is down to its minimum.
    kept = max(0, min(padding, left - minimum))
    trail = min(value.trail, kept)
    lead = kept - trail
    return laid_out(label, start, max(1, left - kept), lead, trail)


def _cycled(options: Sequence[str], value: Any, delta: int) -> Any:
    """The option ``delta`` steps from ``value``, clamped to the ends.

    With no current selection (no default) any step selects the first
    option: moving from index 0 would skip over it.
    """
    try:
        idx = options.index(value)
    except ValueError:
        return options[0]
    return options[max(0, min(len(options) - 1, idx + delta))]


def _selector_value(options: Sequence[str], value: Any, value_style: str) -> _RowValue:
    """``◀ value ▶``: the arrows layer class:select-arrow over the value
    style; at either end the missing arrow's place is kept blank, as
    padding that gives way before the option is cut."""
    try:
        idx = options.index(value)
    except ValueError:
        idx = 0
    arrow_style = f"{value_style} class:select-arrow"
    first, last = idx == 0, idx == len(options) - 1
    text = str(value) if value else ""
    return _RowValue(
        text,
        value_style,
        get_cwidth(text),
        before=() if first else ((arrow_style, "◀ "),),
        after=() if last else ((arrow_style, " ▶"),),
        lead=2 if first else 0,
        trail=2 if last else 0,
    )


def _widest_selector(options: Sequence[str], value: Any) -> int:
    """The most columns a ``◀ option ▶`` selector over ``options`` takes,
    showing any of them or ``value`` (a default can be none of them)."""
    return max(_selector_value(options, shown, "").columns() for shown in [*options, value])


def _description(description: str, selected: bool) -> FormattedText:
    """A field's description row, under its label."""
    style = "class:field-desc-selected" if selected else "class:field-desc"
    return FormattedText([("", "  "), (style, description)])


def _content(lines: list[FormattedText], menu_position: Point | None = None) -> UIContent:
    """UIContent showing ``lines``."""

    def get_line(i: int) -> FormattedText:
        return lines[i] if i < len(lines) else FormattedText([])

    return UIContent(get_line=get_line, line_count=len(lines), menu_position=menu_position)


class FieldControl(RowControl, ABC, Generic[T]):
    """Base class for field controls with view/edit modes.

    Generic over the concrete Field subclass so subclasses get
    typed access to their item-specific fields (e.g. options, width).
    """

    # The keys that move (they pass a dialog that's settling:
    # _scopes._MOVING_KEYS) which change this field's value outside an
    # edit. A settling dialog drops them here, as it drops the keys that
    # answer it: nobody changes what they haven't seen.
    value_keys: ClassVar[frozenset[Keys]] = frozenset()

    def __init__(self, item: T) -> None:
        self._item: T = item
        self._value: Any = item.default
        self._editing = False
        # Where the value starts (set_value_column); None: the right edge.
        self._value_column: _ValueColumn | None = None
        # The field's row, and its description (a text field shows its
        # edit row in its place while editing).
        self._window = Window(self, height=2 if item.description else 1)

    @property
    def item(self) -> T:
        """The Field this control shows."""
        return self._item

    @property
    def value(self) -> Any:
        """Current value of the field."""
        return self._value

    @property
    def is_editing(self) -> bool:
        """Whether the control is in edit mode."""
        return self._editing

    def enter_edit_mode(self) -> None:
        """Enter edit mode. Override in subclasses that support editing."""
        pass

    def confirm_edit(self) -> None:
        """Confirm and exit edit mode. Override in subclasses."""
        self._editing = False

    def cancel_edit(self) -> None:
        """Cancel and exit edit mode. Override in subclasses."""
        self._editing = False

    def abandon_edit(self) -> None:
        """End an edit left open (the dialog closed mid-edit): the value
        goes back as cancel_edit() would leave it, but focus stays where it
        is. Override where cancelling restores a value."""
        self._editing = False

    def set_value_column(self, column: _ValueColumn | None) -> None:
        """Start the value at ``column`` of the row (counted with the marker,
        and depending on the row's width); None puts it at the row's right
        edge."""
        self._value_column = column

    def _column(self, width: int) -> int | None:
        """Where the value starts in a row ``width`` columns wide; None: the
        row's right edge."""
        return None if self._value_column is None else self._value_column.at(width)

    def widest_value(self) -> int:
        """The most columns this field's value takes in full
        (_RowValue.columns): showing any of its options, or what it shows
        now (a text field's value can outgrow it as it's edited); 0 with
        no value on the field's row."""
        return 0

    def preferred_width(self, max_available_width: int) -> int:
        """The columns this field's rows take uncut, so an auto-width box is
        wide enough for them: the marker, the label, the gap and the widest
        value (from the value column when one is set, which counts the
        marker, the longest label and the gap), the row's last column (see
        _layout_row) and, wider still, the description row."""
        description = self._item.description
        return max(self.row_width(), 2 + get_cwidth(description) if description else 0)

    def row_width(self) -> int:
        """The columns the field's own row takes uncut, its description
        aside: the marker, the label and the gap (or the value column) and
        the widest value, then the row's last column."""
        widest = self.widest_value()
        if self._value_column is None:
            return get_cwidth(MARKER) + get_cwidth(self._item.label) + 2 + widest
        return self._value_column.least + widest + 1

    @abstractmethod
    def create_content(self, width: int, height: int) -> UIContent:
        """Create the visual content for this control."""
        pass

    def get_container(self) -> Container:
        """The container this field is drawn in (for use in layouts): its row."""
        return self._window

    @property
    def row_count(self) -> int:
        """Rows this field takes: 1, or 2 with a description."""
        return 2 if self._item.description else 1

    def get_stops(self) -> list[Container]:
        """Where the cursor stops in this field: one place per row the user acts on."""
        return [self.get_container()]

    def start_stop(self) -> Container:
        """Where the cursor lands entering this field: its first stop."""
        return self.get_stops()[0]

    def _check_focus(self) -> bool:
        """Whether the field's row has focus (it's drawn highlighted)."""
        return has_focus(self._window)

    def _build_row(
        self,
        width: int,
        value: _RowValue,
        is_selected: bool,
    ) -> list[FormattedText]:
        """Build the standard field row with optional description.

        ``value`` is laid out by _layout_row at the value column
        (set_value_column), or at the row's right edge with none. Returns a
        list of FormattedText lines (1 or 2 depending on description).
        """
        indicator = MARKER if is_selected else NO_MARKER
        indicator_style = "class:field-indicator" if is_selected else ""
        label_style = "class:field-label-selected" if is_selected else "class:field-label"

        layout = _layout_row(width, self._item.label, self._column(width), value)
        padding = max(1, layout.column - get_cwidth(indicator) - get_cwidth(layout.label))

        row: list[tuple[str, str]] = [
            (indicator_style, indicator),
            (label_style, layout.label),
            ("", " " * padding),
            *value.fragments(layout),
        ]

        lines = [FormattedText(row)]
        if self._item.description:
            lines.append(_description(self._item.description, is_selected))
        return lines


class CheckboxFieldControl(FieldControl[CheckboxField]):
    """Checkbox control that toggles on Space/Enter, and Left/Right."""

    value_keys = frozenset({Keys.Left, Keys.Right})

    @property
    def hints(self) -> frozenset[str]:
        return frozenset({"Space toggle"})

    def widest_value(self) -> int:
        return get_cwidth("false")  # wider than "true"

    def toggle(self) -> None:
        """Toggle the checkbox value."""
        self._value = not self._value

    def create_content(self, width: int, height: int) -> UIContent:
        """Render the checkbox row."""
        is_selected = self._check_focus()
        if self._value:
            value_text = "true"
            value_style = "class:field-value-true-selected" if is_selected else "class:field-value-true"
        else:
            value_text = "false"
            value_style = "class:field-value-false-selected" if is_selected else "class:field-value-false"
        value = _RowValue(value_text, value_style, get_cwidth(value_text))
        return _content(self._build_row(width, value, is_selected))

    def get_key_bindings(self) -> KeyBindings:
        """Key bindings for checkbox."""
        kb = KeyBindings()

        @kb.add("space")
        @kb.add("enter")
        @kb.add("left")
        @kb.add("right")
        def _toggle(event: Any) -> None:
            self.toggle()

        return kb


class SelectFieldControl(FieldControl[SelectField]):
    """Inline select control that cycles through options with Left/Right keys."""

    value_keys = frozenset({Keys.Left, Keys.Right})

    @property
    def hints(self) -> frozenset[str]:
        return frozenset({"←→ change"})

    def widest_value(self) -> int:
        return _widest_selector(self._item.options, self._value)

    def cycle(self, delta: int) -> None:
        """Move through options by delta (+1 or -1), clamped to boundaries."""
        self._value = _cycled(self._item.options, self._value, delta)

    def create_content(self, width: int, height: int) -> UIContent:
        """Render the inline select row with left/right arrows."""
        is_selected = self._check_focus()
        value_style = "class:field-value-selected" if is_selected else "class:field-value"
        value = _selector_value(self._item.options, self._value, value_style)
        return _content(self._build_row(width, value, is_selected))

    def get_key_bindings(self) -> KeyBindings:
        """←/→ step back and forward through the options, Space forward."""
        kb = KeyBindings()

        @kb.add("left")
        def _prev(event: Any) -> None:
            self.cycle(-1)

        @kb.add("right")
        @kb.add("space")
        def _next(event: Any) -> None:
            self.cycle(1)

        return kb


class DropdownFieldControl(FieldControl[DropdownField]):
    """Dropdown control with floating menu in edit mode."""

    def __init__(self, item: DropdownField) -> None:
        super().__init__(item)
        self._original_value: Any = item.default
        self._selected_index = 0  # Index in dropdown list during edit
        self._scroll_offset = 0  # The menu's first option shown, kept by the menu as it draws
        self._app_ref: Any = None
        # The popup menu. Its height is the terminal's to give: the options
        # asked for, fewer where there's no room (the menu then scrolls and
        # shows a scrollbar). So is its width: narrower than the terminal,
        # the options are cut (a fixed width drew an empty frame).
        menu_width = self._get_dropdown_width()
        self._menu_window = Window(
            _DropdownMenuControl(self),
            width=Dimension(min=1, preferred=menu_width, max=menu_width),
            height=Dimension(min=1, preferred=self._preferred_menu_rows()),
            style="class:field-dropdown",
        )

    def widest_value(self) -> int:
        shown = [*self._item.options, str(self._value) if self._value else ""]
        return max(self._menu_value(text, "").columns() for text in shown)

    def _menu_value(self, text: str, style: str) -> _RowValue:
        """``text`` within the dropdown's width (left-justified when it
        starts at a column, so the ▼ marks line up), then the indicator."""
        return _RowValue(
            text,
            style,
            self._get_dropdown_width(),
            left=self._value_column is not None,
            after=((style, " "), (f"{style} class:select-arrow", "▼")),
        )

    def _preferred_menu_rows(self) -> int:
        """Option rows the menu asks for; it gets fewer when there is no room."""
        return max(1, min(len(self._item.options), self._item.height))

    def _get_dropdown_width(self) -> int:
        """Calculate dropdown width based on the field."""
        item = self._item
        if item.width is not None:
            return item.width
        # Auto-size based on longest option
        max_opt = max((get_cwidth(opt) for opt in item.options), default=10)
        width = max_opt + 4  # Add padding for indicator
        if item.max_width is not None:
            width = min(width, item.max_width)
        return width

    def enter_edit_mode(self, app: Any = None) -> None:
        """Enter edit mode - show floating dropdown menu."""
        self._original_value = self._value
        # Set selected index to current value
        try:
            self._selected_index = self._item.options.index(self._value)
        except (ValueError, IndexError):
            self._selected_index = 0
        self._scroll_offset = 0
        self._editing = True
        self._app_ref = app
        if app:
            app.invalidate()

    def confirm_edit(self) -> None:
        """Confirm edit - save selected value."""
        if self._item.options and 0 <= self._selected_index < len(self._item.options):
            self._value = self._item.options[self._selected_index]
        self._editing = False
        if self._app_ref:
            self._app_ref.layout.focus(self._window)
            self._app_ref.invalidate()

    def abandon_edit(self) -> None:
        self._value = self._original_value
        self._editing = False

    def cancel_edit(self) -> None:
        """Cancel edit - restore original value."""
        self.abandon_edit()
        if self._app_ref:
            self._app_ref.layout.focus(self._window)
            self._app_ref.invalidate()

    def _move_selection(self, delta: int) -> None:
        """Move selection by delta, clamping to bounds."""
        new_index = self._selected_index + delta
        new_index = max(0, min(new_index, len(self._item.options) - 1))
        self._selected_index = new_index

    def create_content(self, width: int, height: int) -> UIContent:
        """Render the dropdown row with down arrow indicator."""
        is_selected = self._check_focus()
        value_style = "class:field-value-selected" if is_selected else "class:field-value"
        value = self._menu_value(str(self._value) if self._value else "", value_style)
        lines = self._build_row(width, value, is_selected)
        # The menu opens under the value, where this row draws it (get_float).
        # prompt_toolkit's menu position counts characters into the line, not
        # terminal columns: those drawn ahead of it.
        drawn = 2 + len(value.after)
        ahead = lines[0][: len(lines[0]) - drawn]
        return _content(lines, Point(x=sum(len(text) for _, text, *_ in ahead), y=0))

    def get_float(self) -> Float:
        """The Float for the dropdown menu, for the session's float layer
        over the whole screen (Dialog._screen_floats)."""
        framed_menu = Frame(
            body=self._menu_window,
            style="class:field-dropdown-border",
        )

        # Directly under its row, at the value: the menu position the row gives
        # (create_content). prompt_toolkit shrinks the float where there is
        # no room below, or flips it above the row when there is more there.
        return Float(
            content=ConditionalContainer(
                content=framed_menu,
                # Left out of the app's last frame, with its dialog.
                filter=Condition(lambda: self._editing) & ~is_done,
            ),
            attach_to_window=self._window,
            xcursor=True,
            ycursor=True,
        )

    def get_key_bindings(self) -> KeyBindings:
        """The menu's keys: Enter or Space opens it, ↑↓ choose, Enter keeps
        the choice and Escape (or Ctrl+C) puts the old value back."""
        kb = KeyBindings()
        popup_closed = Condition(lambda: not self._editing)
        editing = Condition(lambda: self._editing)

        @kb.add("enter", filter=popup_closed)
        @kb.add("space", filter=popup_closed)
        def _enter_edit(event: Any) -> None:
            self.enter_edit_mode(event.app)

        # Edit mode bindings (active when the popup is open)
        @kb.add("up", filter=editing)
        def _up(event: Any) -> None:
            self._move_selection(-1)

        @kb.add("down", filter=editing)
        def _down(event: Any) -> None:
            self._move_selection(1)

        @kb.add("enter", filter=editing)
        def _confirm(event: Any) -> None:
            self.confirm_edit()

        # Ctrl+C (SIGINT while the session prints) ends the edit as Escape
        # does: the focused field's keys outrank the dialog's Ctrl+C, which
        # closes the dialog.
        @kb.add("escape", filter=editing)
        @kb.add("c-c", filter=editing)
        @kb.add("<sigint>", filter=editing)
        def _cancel(event: Any) -> None:
            self.cancel_edit()

        return kb


class _DropdownMenuControl(UIControl):
    """Internal UIControl for rendering floating dropdown menu."""

    def __init__(self, dropdown: DropdownFieldControl) -> None:
        self._dropdown = dropdown

    def create_content(self, width: int, height: int) -> UIContent:
        """Render the options that fit ``height`` rows, scrolled to keep the
        selected one in view, with a scrollbar when not all of them show (and
        the menu is wider than one column)."""
        dropdown = self._dropdown
        options = dropdown._item.options
        selected = dropdown._selected_index
        count = len(options)
        height = max(1, height)

        scrolls = count > height
        scrollbar = scrolls and width > 1
        text_width = width - 1 if scrollbar else width
        offset = min(dropdown._scroll_offset, max(0, count - height))
        if selected < offset:
            offset = selected
        elif selected >= offset + height:
            offset = selected - height + 1
        dropdown._scroll_offset = offset

        # The scrollbar's thumb: its size and place along the track.
        thumb = max(1, height * height // count) if scrolls else 0
        thumb_top = offset * (height - thumb) // (count - height) if scrolls else 0

        lines = []
        for row, i in enumerate(range(offset, min(count, offset + height))):
            opt = options[i]
            style = "class:field-dropdown-selected" if i == selected else "class:field-dropdown-item"
            # Cut and padded in terminal columns: a wide character takes two.
            text = _justify(cut(opt, text_width), text_width, True)
            fragments = [(style, text)]
            if scrollbar:
                on_thumb = thumb_top <= row < thumb_top + thumb
                fragments.append(("class:scrollbar.button" if on_thumb else "class:scrollbar.background", " "))
            lines.append(FormattedText(fragments))

        return UIContent(get_line=lambda i: lines[i], line_count=len(lines))

    def is_focusable(self) -> bool:
        return False  # Menu is not focusable, control handles keys


class TextFieldControl(FieldControl[TextField]):
    """Text input control with view/edit modes."""

    def __init__(self, item: TextField) -> None:
        super().__init__(item)
        self._original_value: str = item.default
        self._buffer = Buffer(multiline=False)
        self._app_ref: Any = None  # Store app reference for focus management
        # The input field. It takes the width the row gives it; the buffer
        # scrolls long text sideways.
        self._buffer_window = Window(
            BufferControl(
                buffer=self._buffer,
                key_bindings=self._edit_key_bindings(),
                input_processors=[PasswordProcessor()] if item.password else None,
            ),
            style="class:text-area",
        )
        self._edit_container = self._build_edit_container()
        self._container = DynamicContainer(self._get_current_container)

    def enter_edit_mode(self, app: Any = None) -> None:
        """Enter edit mode - populate buffer with current value."""
        self._original_value = self._value
        # A value from values= may not be a str (a port number): it's
        # edited as its text, and an edited value is a str.
        self._buffer.text = self._text()
        self._buffer.cursor_position = len(self._buffer.text)
        self._editing = True
        self._app_ref = app
        if app:
            app.layout.focus(self._buffer_window)
            # The row swapped for the edit row: keys find the dialog's
            # bindings through parent links, which only a redraw refreshes.
            app.layout.update_parents_relations()

    def confirm_edit(self) -> None:
        """Confirm edit - save buffer to value."""
        self._value = self._buffer.text
        self._editing = False
        # Restore focus to the field's row
        if self._app_ref:
            self._app_ref.layout.focus(self._window)
            self._app_ref.layout.update_parents_relations()

    def abandon_edit(self) -> None:
        self._value = self._original_value
        self._editing = False

    def cancel_edit(self) -> None:
        """Cancel edit - restore original value."""
        self.abandon_edit()
        # Restore focus to the field's row
        if self._app_ref:
            self._app_ref.layout.focus(self._window)
            self._app_ref.layout.update_parents_relations()

    def create_content(self, width: int, height: int) -> UIContent:
        """Render the text row in view mode."""
        if self._editing:
            # Edit mode handled by get_container's DynamicContainer
            return _content([])

        is_selected = self._check_focus()
        if not self._text():
            value_style = "class:field-desc-selected" if is_selected else "class:field-desc"
        else:
            value_style = "class:field-value-selected" if is_selected else "class:field-value"
        return _content(self._build_row(width, self._row_value(value_style), is_selected))

    def _text(self) -> str:
        """The value as text: "" for None, str() of anything else (0 too)."""
        return "" if self._value is None else str(self._value)

    def _shown_value(self) -> str:
        """The value as its row shows it."""
        text = self._text()
        if not text:
            return "(empty)"
        return "••••••" if self._item.password else text

    def widest_value(self) -> int:
        return self._row_value("").columns()

    def _row_value(self, style: str) -> _RowValue:
        """The value within the field's width: left-justified at a value column,
        else right-justified."""
        return _RowValue(
            self._shown_value(), style, self._item.width, left=self._value_column is not None
        )

    def get_container(self) -> Container:
        """Return the (cached) container that switches between view/edit modes."""
        return self._container

    def _get_current_container(self) -> Container:
        """The edit row while editing, else the field's row."""
        return self._edit_container if self._editing else self._window

    def _edit_key_bindings(self) -> KeyBindings:
        """The input field's keys: Enter keeps the edit, Escape (or Ctrl+C)
        drops it."""
        kb = KeyBindings()

        @kb.add("enter")
        def _confirm(event: Any) -> None:
            self.confirm_edit()

        # Ctrl+C (SIGINT while the session prints) ends the edit as Escape
        # does: the focused field's keys outrank the dialog's Ctrl+C, which
        # closes the dialog.
        @kb.add("escape")
        @kb.add("c-c")
        @kb.add("<sigint>")
        def _cancel(event: Any) -> None:
            self.cancel_edit()

        return kb

    def _build_edit_container(self) -> Container:
        """The edit row (the input field where the value was drawn), and the
        description under it."""
        row = _EditRow(self, self._buffer_window)
        if not self._item.description:
            return row
        description = Window(
            FormattedTextControl(lambda: _description(self._item.description, True)), height=1
        )
        return HSplit([row, description])

    def get_key_bindings(self) -> KeyBindings:
        """Key bindings for view mode (Enter to edit)."""
        kb = KeyBindings()

        @kb.add("enter", filter=Condition(lambda: not self._editing))
        def _enter_edit(event: Any) -> None:
            self.enter_edit_mode(event.app)

        return kb


class _EditRow(Container):
    """A text field's row while its value is edited: the label, cut with
    "…" to fit, then the input field where the row draws the value
    (_layout_row), at the width it gives. Laid out from the row's width at
    each redraw, so a row too narrow for the column keeps the field, as it
    keeps the value. The field keeps min(8, its width) columns: the label
    is cut further to keep them."""

    def __init__(self, control: TextFieldControl, editor: Window) -> None:
        self._control = control
        self._editor = editor   # the input field's window
        self._label = Window(_MarkedLabel(control.item))
        self._rest = Window()

    def reset(self) -> None:
        for child in self.get_children():
            child.reset()

    def preferred_width(self, max_available_width: int) -> Dimension:
        # The view row's width, so the box keeps its width as the edit
        # starts, though a value wider than the field's width is wider than the
        # input field.
        return Dimension(min=0, preferred=self._control.row_width())

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return Dimension.exact(1)

    def write_to_screen(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
        z_index: int | None,
    ) -> None:
        width = write_position.width
        control = self._control
        field_width = control.item.width
        layout = _layout_row(
            width,
            control.item.label,
            control._column(width),
            # The field doesn't depend on the buffer: its width, scrolling
            # long text, whatever the text (or password) is.
            _RowValue("", "", field_width, left=control._value_column is not None),
            min_field=min(8, field_width),
        )
        start = max(0, min(layout.column, width))
        editor_width = min(layout.field, width - start)
        x = write_position.xpos
        children = ((self._label, start), (self._editor, editor_width), (self._rest, width - start - editor_width))
        for child, child_width in children:
            child.write_to_screen(
                screen,
                mouse_handlers,
                WritePosition(x, write_position.ypos, child_width, write_position.height),
                parent_style,
                erase_bg,
                z_index,
            )
            x += child_width

    def get_children(self) -> list[Container]:
        return [self._label, self._editor, self._rest]


class _MarkedLabel(UIControl):
    """A highlighted field's label after the marker, cut with "…" to keep
    a blank column at the end of the width it's drawn in."""

    def __init__(self, item: Field) -> None:
        self._item = item

    def create_content(self, width: int, height: int) -> UIContent:
        label = cut(self._item.label, width - get_cwidth(MARKER) - 1)
        line = FormattedText([
            ("class:field-indicator", MARKER),
            ("class:field-label-selected", label),
        ])
        return UIContent(get_line=lambda i: line, line_count=1)


class OptionsFieldControl(FieldControl[Any]):
    """A check, radio or choice list field: its label row, then one OptionRow
    per option. The options are the cursor stops; the label takes no focus."""

    def __init__(self, item: ChecklistField | RadioField | ChoiceField) -> None:
        super().__init__(item)
        # With no label and no description, just the options, not indented:
        # a dialog's text stands in for the label (checklist_dialog).
        self._labelled = bool(item.label or item.description)
        indent = 2 if self._labelled else 0
        if isinstance(item, ChecklistField):
            self._group = OptionGroup(item.options, multiple=True, selected=list(item.default), indent=indent)
        elif isinstance(item, ChoiceField):
            # Always a pick: the default, or the first option.
            default = item.default
            pick = default if default is not None and default in item.options else item.options[0]
            self._group = OptionGroup(
                item.options, multiple=False, selected=[pick], indent=indent, marks=False
            )
        else:
            picked = [item.default] if item.default is not None else []
            self._group = OptionGroup(item.options, multiple=False, selected=picked, indent=indent)
        rows = [row.window for row in self._group.rows]
        self._container = HSplit([self._window, *rows] if self._labelled else rows)

    def preferred_width(self, max_available_width: int) -> int:
        """The label row's columns (and its description's); the option rows
        say their own."""
        description = self._item.description
        label = get_cwidth(NO_MARKER) + get_cwidth(self._item.label)
        return max(label, 2 + get_cwidth(description) if description else 0)

    @property
    def value(self) -> Any:
        """The checked options (check list) or the picked one (radio or choice list)."""
        return self._group.checked if self._group.multiple else self._group.picked

    def set_alone(self, accept: Callable[[], None] | None) -> None:
        """A choice list alone in its dialog: Enter, after picking, runs
        ``accept``. None: Enter just picks."""
        self._group.on_enter = accept

    @property
    def row_count(self) -> int:
        label_rows = super().row_count if self._labelled else 0
        return label_rows + len(self._group.rows)

    def is_focusable(self) -> bool:
        return False  # the label row; the option rows take focus

    def get_container(self) -> Container:
        return self._container

    def get_stops(self) -> list[Container]:
        return [row.window for row in self._group.rows]

    def start_stop(self) -> Container:
        """A radio list's picked option, else the first option."""
        picked = None if self._group.multiple else self._group.picked
        for row in self._group.rows:
            if row.option == picked:
                return row.window
        return self._group.rows[0].window

    def create_content(self, width: int, height: int) -> UIContent:
        """The label row (and description), highlighted while an option has focus."""
        selected = any(has_focus(row.window) for row in self._group.rows)
        label_style = "class:field-label-selected" if selected else "class:field-label"
        lines = [FormattedText([("", NO_MARKER), (label_style, self._item.label)])]
        if self._item.description:
            lines.append(_description(self._item.description, selected))
        return _content(lines)


def _control_for(field: Field) -> FieldControl:
    """The control that shows ``field``."""
    if isinstance(field, (ChecklistField, RadioField, ChoiceField)):
        return OptionsFieldControl(field)
    if isinstance(field, CheckboxField):
        return CheckboxFieldControl(field)
    if isinstance(field, DropdownField):
        return DropdownFieldControl(field)
    if isinstance(field, SelectField):
        return SelectFieldControl(field)
    if isinstance(field, TextField):
        return TextFieldControl(field)
    raise TypeError(
        "Dialog fields must be TextField, CheckboxField, SelectField, "
        f"DropdownField, ChecklistField, RadioField or ChoiceField; got {type(field).__name__}"
    )


class _Form:
    """A dialog's fields (Dialog.fields): one control each, holding its value
    from the dialog's creation on."""

    def __init__(self, fields: Sequence[Field]) -> None:
        self.controls: list[FieldControl] = [_control_for(f) for f in fields]
        keys: set[str] = set()
        for control in self.controls:
            key = control.item.key
            if key in keys:
                raise ValueError(f"Dialog fields need unique keys; {key!r} is used twice")
            keys.add(key)

    @property
    def values(self) -> dict[str, Any]:
        """Each field's current value by key, in field order."""
        return {control.item.key: control.value for control in self.controls}

    def is_editing(self) -> bool:
        """Whether a field is being edited (a text field, an open menu)."""
        return any(control.is_editing for control in self.controls)

    def stops(self) -> list[Container]:
        """Every cursor stop in the fields, top to bottom."""
        return [stop for control in self.controls for stop in control.get_stops()]

    def start(self) -> Container | None:
        """Where the cursor starts in the fields: the first field's start (a
        radio list's picked option); None without fields."""
        return self.controls[0].start_stop() if self.controls else None

    def set_alone(self, nothing_else: bool, accept: Callable[[], None]) -> None:
        """A ChoiceField that's the only field, with ``nothing_else`` in the
        dialog taking focus, is alone: Enter on an option picks it and runs
        ``accept``. Any other ChoiceField's Enter just picks."""
        alone = nothing_else and len(self.controls) == 1
        for control in self.controls:
            if isinstance(control, OptionsFieldControl) and isinstance(control.item, ChoiceField):
                control.set_alone(accept if alone else None)

    def container(self, placement: Placement, align_values: AlignValues) -> HSplit | None:
        """The fields one under another, laid out for ``placement`` with
        values at ``align_values``, with their keys; None without fields."""
        if not self.controls:
            return None
        inline = placement == "inline"
        for control in self.controls:
            if control.is_editing:
                control.abandon_edit()   # a dialog closed mid-edit
        column = self._value_column(align_values)
        for control in self.controls:
            control.set_value_column(column)
        # An empty window_too_small: no "Window too small" flash while the
        # layout settles.
        return HSplit(
            [control.get_container() for control in self.controls],
            key_bindings=None if inline else self._key_bindings(),
            window_too_small=Window(),
        )

    def floats(self) -> list[Float]:
        """The dropdown menus, to float over the whole screen, not the form,
        so each is sized by the room the terminal has around its row."""
        return [c.get_float() for c in self.controls if isinstance(c, DropdownFieldControl)]

    def _value_column(self, align_values: AlignValues) -> _ValueColumn | None:
        """Where values start (align_values); None: the row's right edge."""
        if align_values == "right":
            return None
        if align_values != "labels":
            return _ValueColumn(int(align_values))
        # Check, radio and choice lists have their label, and description,
        # on rows with no value. A description starts where labels do (under
        # the marker's columns).
        rows = [c for c in self.controls if not isinstance(c, OptionsFieldControl)]

        def after(texts: Iterable[str]) -> int:
            return get_cwidth(MARKER) + max((get_cwidth(t) for t in texts), default=0) + 2

        return _ValueColumn(
            after(c.item.label for c in rows),
            after(c.item.description for c in rows),
            max((c.widest_value() for c in rows), default=0),
        )

    def _key_bindings(self) -> KeyBindingsBase:
        """In a box, ↑↓ move a row at a time (inline, the dialog's own cursor
        walks fields and actions alike)."""
        return RowNavigator(self.stops, is_editing=self.is_editing).key_bindings()

    def tab_bindings(self, before: Callable[[], list[Container]]) -> KeyBindings:
        """A box's Tab / Shift+Tab: a group at a time, in order. Each
        focusable window ``before()`` returns (the body above the fields) is
        a group, and each field is one, entered at its start (a radio list's
        picked option). Tab goes on to the buttons after the last group (with
        none, round to the first group); Shift+Tab stays at the first (no
        wrap to the buttons)."""
        editing = Condition(self.is_editing)
        idle = ~editing
        kb = KeyBindings()

        # The cursor stays in an edit: the key is spent here, before the
        # dialog widget's Tab (focus_next / focus_previous) can move it.
        @kb.add("tab", filter=editing)
        @kb.add("s-tab", filter=editing)
        def _stay(event: Any) -> None:
            pass

        def groups() -> list[tuple[list[Container], Container]]:
            found: list[tuple[list[Container], Container]] = [([w], w) for w in before()]
            found.extend((c.get_stops(), c.start_stop()) for c in self.controls)
            return found

        def current(layout: Layout, found: list[tuple[list[Container], Container]]) -> int | None:
            for i, (stops, _) in enumerate(found):
                if any(layout.has_focus(stop) for stop in stops):
                    return i
            return None

        @kb.add("tab", filter=idle)
        def _next_group(event: Any) -> None:
            found = groups()
            index = current(event.app.layout, found)
            if index is not None and index < len(found) - 1:
                event.app.layout.focus(found[index + 1][1])
            else:
                # After the last group: on to the buttons, or with none,
                # round to the first group.
                event.app.layout.focus(self.stops()[-1] if self.stops() else found[-1][1])
                event.app.layout.focus_next()
                self._enter_at_start(event.app.layout)

        @kb.add("s-tab", filter=idle)
        def _previous_group(event: Any) -> None:
            found = groups()
            index = current(event.app.layout, found)
            if index is not None and index > 0:
                event.app.layout.focus(found[index - 1][1])

        return kb

    def button_tab_bindings(self) -> KeyBindings:
        """A box button's Tab / Shift+Tab: on to the next or previous window,
        as the dialog widget's own keys go (round from the last button to the
        first window, the body's or else the first field's; back from the
        first button to the last field), but a field they land in is entered
        at its start (a radio list's picked option), as Tab between fields
        enters it."""
        kb = KeyBindings()

        @kb.add("tab")
        def _next(event: Any) -> None:
            event.app.layout.focus_next()
            self._enter_at_start(event.app.layout)

        @kb.add("s-tab")
        def _previous(event: Any) -> None:
            event.app.layout.focus_previous()
            self._enter_at_start(event.app.layout)

        return kb

    def _enter_at_start(self, layout: Layout) -> None:
        """With the cursor just moved into a field, move it to the field's
        start (a radio list's picked option)."""
        for control in self.controls:
            if any(layout.has_focus(stop) for stop in control.get_stops()):
                layout.focus(control.start_stop())
                return

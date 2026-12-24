"""
Dialog system for ThinkingPromptSession.

Provides dialogs that integrate with the existing Application layout, shown
two ways: as a box floating over the session, or inline, as rows under the
prompt. This avoids the issues with prompt_toolkit's built-in dialog
shortcuts, which create their own Application and cause rendering conflicts.

Example usage:

    # Built-in dialogs
    result = await session.yes_no_dialog("Confirm", "Are you sure?")
    await session.message_dialog("Info", "Operation completed.")
    choice = await session.button_dialog("Action", "What to do?", ["Save", "Discard"])

    # A dialog built with arguments
    result = await session.show_dialog(Dialog(
        "Custom",
        "Enter your choice:",
        [ButtonConfig("OK", result=True), ButtonConfig("Cancel", result=False)],
    ))

    # A custom dialog via subclass (from prompt_toolkit.widgets import Label)
    class MyDialog(Dialog):
        title = "My Dialog"

        def build_body(self):
            return Label("Custom content")

        def get_buttons(self):
            return [ButtonConfig("OK", result=True)]

    result = await session.show_dialog(MyDialog())
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    cast,
)

from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import AnyFormattedText, FormattedText
from prompt_toolkit.formatted_text.base import OneStyleAndTextTuple
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.key_bindings import Binding
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import AnyContainer, Container, Float, HSplit, Window, to_container
from prompt_toolkit.layout.containers import is_container
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Label

from ._scopes import (
    _ALT_KEYS,
    _DIALOG_TTIMEOUTLEN,
    Opening,
    State,
    call_in,
    innermost_opening_of,
)
from ._text import checked_fragments, drawn_text, format_exception_detail
from .dialog_box import BoxPresenter
from .dialog_inline import InlinePresenter, InlineView
from .dialog_scroll import (
    OverflowScrollbar,
    ScrollRegion,
    enclosing_region,
    focusable_windows,
    overflow_scrollbars,
)
from .fields import (
    AlignValues,
    ChecklistField,
    ChoiceField,
    Field,
    _check_align_values,
    _check_default,
    _checked_defaults,
    _checked_options,
    _Form,
)
from .rows import RowControl
from .types import Placement, check_count, check_flag, check_placement

if TYPE_CHECKING:
    from .session import ThinkingPromptSession

logger = logging.getLogger(__name__)

# How long prompt_toolkit waits, after an Escape, for the rest of an Alt key
# (its timeoutlen) while a dialog is open; after other keys it keeps its own.
# Escape starts the Alt keys: at its usual 1 s, Escape ended an edit 1.5 s
# after it was pressed (the terminal's hold on it comes first,
# _DIALOG_TTIMEOUTLEN).
_DIALOG_TIMEOUTLEN = 0.05


@dataclass(frozen=True)
class ButtonConfig:
    """
    A dialog button.

    Attributes:
        text: Button label text.
        result: Value the dialog returns when this button is clicked.
        focused: If True, this button gets initial focus (the first one wins).
        style: A prompt_toolkit style string for the button
            ("bg:ansired fg:ansiwhite bold"; not Rich's "bright_red"). In a
            box it colors the button focused or not, and focus swaps its
            colors (reverse video): give it both colors. Inline, it colors
            the action's row. ("dim" needs prompt_toolkit 3.0.52 or later.)
        handler: Optional function run on click instead of returning
            ``result``. It decides what happens: call ``set_result(...)`` or
            ``cancel()`` on the dialog to close it, or return without closing
            (e.g. while input fails validation). It's a regular function:
            to run async work, start a task in a named function, keep a
            reference to it and return None. A handler that returns an
            awaitable is reported as an error (a task it started still runs).

    ``text`` can be passed by position; the rest by name.

    Raises:
        ValueError: If text or style isn't a str, style is one
            prompt_toolkit can't use, focused isn't True or False, or both a
            result and a handler are given.
        TypeError: If handler isn't a function, or is an async one.
    """
    text: str
    _: KW_ONLY
    result: Any = None
    focused: bool = False
    style: str = ""
    handler: Callable[[], object] | None = None

    def __post_init__(self) -> None:
        for name in ("text", "style"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise ValueError(f"ButtonConfig {name} must be a str, got {value!r}")
        try:
            # As prompt_toolkit reads it on the button's text: a style it
            # can't use raised at every redraw of the dialog.
            Style([]).get_attrs_for_style_str(self.style)
        except (ValueError, AssertionError) as exc:
            raise ValueError(
                f"ButtonConfig {self.text!r}: style {self.style!r} isn't one "
                f"prompt_toolkit can use: {exc}"
            ) from None
        check_flag("ButtonConfig focused", self.focused)
        if self.handler is not None and self.result is not None:
            raise ValueError(
                "ButtonConfig takes a result or a handler, not both: a handler "
                "decides the result itself (dialog.set_result(...))."
            )
        if self.handler is not None and not callable(self.handler):
            raise TypeError(
                f"ButtonConfig {self.text!r}: handler must be a function (or None), got {self.handler!r}"
            )
        if inspect.iscoroutinefunction(self.handler):
            raise TypeError(
                "ButtonConfig handler must be a regular function, not async: "
                "start async work from it (e.g. asyncio.ensure_future(...)) "
                "and call dialog.set_result(...) when it's done (once the "
                "dialog has closed, that answers nothing)."
            )


class _NotPassed:
    """Type of the marker for Dialog() arguments that weren't passed."""

    def __repr__(self) -> str:
        return "<not passed>"


# Dialog() leaves an option at its class default unless the argument is
# passed. None can't mark "not passed": it's a meaningful value for
# escape_result, width and max_height.
_NOT_PASSED = _NotPassed()


class Dialog:
    """
    A dialog shown over the running session that returns a result.

    Build one with arguments for simple dialogs, or subclass it and
    override build_body() / get_buttons() for custom ones. It's drawn as a
    box (prompt_toolkit's ``Dialog`` widget) or inline, as rows under the
    prompt (see ``placement``); this class holds what the dialog asks and
    returns: the result, Escape handling and the options below.

    Nobody answers a dialog they haven't seen: it takes no keys until it
    has been drawn (while a "too small" notice stands in for it, only
    Escape, if escapable, and Ctrl+C). After its first draw, and after
    it's drawn again following a notice, it ignores the keys that answer
    it (Enter, Space, Escape, Ctrl+C, letters, digits, a paste) until
    0.4 s pass with no key; the arrows, Home/End, PgUp/PgDn, Tab and
    Shift+Tab move meanwhile (but Left and Right on a checkbox or select
    field, which change it, wait too). For 0.4 s after a field edit ends,
    only Escape and Ctrl+C (a second one would close the form) and,
    inline, the digits that run a numbered action are ignored. Escape is
    read at once: while a dialog is open, the wait that tells a lone
    Escape from the start of another key is 0.05 s. Ctrl+C closes the
    dialog as Escape does, with escape_result, even if it isn't
    escapable: the code that awaits it goes on, and so does the running
    query (a second Ctrl+C, at the prompt, cancels it). In a field edit,
    Escape and Ctrl+C end the edit. Escape read with an arrow (Alt+arrow)
    is ignored; Escape with a letter closes the dialog. Two-key bindings
    work once it has settled.

    The class attributes are the only defaults: constructor arguments
    override them per instance, subclasses override them as class attributes.

    Attributes:
        title: Title (a str), shown in the box's frame or as the first
            inline row (default: none).
        body: Text (str, HTML, ANSI, FormattedText, or a callable returning
            one), shown in a Label, or any prompt_toolkit container.
        buttons: ButtonConfigs (default: none). A dialog needs something to
            focus: at least one button, fields, or a focusable body (e.g. a
            TextArea, closed with Escape).
        fields: Form fields shown under the body: TextField, CheckboxField,
            SelectField, DropdownField, ChecklistField, RadioField,
            ChoiceField. Their keys must be unique; ``values`` holds what
            they're set to. Read when the dialog is created and each time
            it's shown.
        align_values: Where field values start: "labels" (default: two
            columns after the longest label or description), "right" (the
            row's right edge) or a column number (longer labels cut with "…").
        escape_result: What Escape, Ctrl+C and cancel() return (default
            None).
        escapable: If False, Escape does nothing (default True); Ctrl+C
            still closes the dialog.
        width: The box's columns, never fewer than its buttons take; "full"
            for all the terminal's columns; None (default) to fit its
            content. Box dialogs only.
        max_height: The most rows the dialog takes, all of it counted (a
            box's border, title and buttons; an inline dialog's title,
            body, actions and hint); content that doesn't fit scrolls.
            None (default): the terminal's rows less the prompt's. Without
            it, an inline dialog also keeps its rows and actions within 12.
        placement: "box" (a framed dialog floating over the rows between
            the prompt and the status bar, scrolling what doesn't fit, or
            centered when those are fewer than its smallest size), "inline"
            (those rows themselves), or None (default) for the session's
            ``dialog_placement``.

    The fields' starting values can also be passed to the constructor as
    ``values``: a mapping of field keys to values, over the fields'
    defaults (keys that aren't fields are ignored, so a whole config dict
    will do). Each show starts afresh from these, or from the defaults: what
    an earlier show left, cancelled edits too, is gone. The mapping is read
    when the dialog is created and again each time it's shown, so a dialog
    kept for reuse with ``values=config`` starts from the config as it is
    then; each value is checked as the field's default is.

    The arguments are checked when the dialog is created; a subclass's own
    ``title``, ``body``, ``escapable`` and ``buttons`` (class attributes, or
    properties reading what its ``__init__`` sets), and attributes set after
    it's made, when it's shown (a subclass's own ``fields`` when it's made
    too: the form is built from them then). A callable body whose result
    isn't text draws nothing (logged once), as a callable status does. ``fields`` and
    ``buttons`` must be sequences (a list or a tuple) of fields and of
    ButtonConfigs, and ``values`` a mapping, else TypeError; a value of the
    right kind that isn't one an option takes raises ValueError.

    Example:
        # Built with arguments
        ok = await session.show_dialog(Dialog(
            "Delete?",
            "This can't be undone.",
            [ButtonConfig("Delete", result=True), ButtonConfig("Keep", result=False)],
            escapable=False,
        ))

        # Subclassed
        class LoginDialog(Dialog):
            title = "Login"
            fields = [TextField("user", "Username")]

            def get_buttons(self):
                return [
                    ButtonConfig("Login", handler=self.on_login),
                    ButtonConfig("Cancel", handler=self.cancel),
                ]

            def on_login(self):
                if self.values["user"]:  # stays open while empty
                    self.set_result(self.values)
    """

    title: str = ""
    body: AnyFormattedText | Sequence[OneStyleAndTextTuple] | AnyContainer = ""
    buttons: Sequence[ButtonConfig] = ()
    # Form fields, under the body (see thinking_prompt.fields).
    fields: Sequence[Field] = ()
    # Where field values start: "labels", "right" or a column.
    align_values: AlignValues = "labels"
    escape_result: Any = None
    escapable: bool = True
    width: int | Literal["full"] | None = None
    # The most rows the dialog takes; what doesn't fit scrolls. None: the
    # terminal's rows less the prompt's.
    max_height: int | None = None
    # "box", "inline", or None for the session's dialog_placement.
    placement: Placement | None = None

    def __init__(
        self,
        title: str | _NotPassed = _NOT_PASSED,
        body: AnyFormattedText | Sequence[OneStyleAndTextTuple] | AnyContainer | _NotPassed = _NOT_PASSED,
        buttons: Sequence[ButtonConfig] | _NotPassed = _NOT_PASSED,
        *,
        escape_result: Any = _NOT_PASSED,
        escapable: bool | _NotPassed = _NOT_PASSED,
        width: int | Literal["full"] | None | _NotPassed = _NOT_PASSED,
        max_height: int | None | _NotPassed = _NOT_PASSED,
        placement: Placement | None | _NotPassed = _NOT_PASSED,
        fields: Sequence[Field] | _NotPassed = _NOT_PASSED,
        align_values: AlignValues | _NotPassed = _NOT_PASSED,
        values: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(placement, _NotPassed):
            check_placement(placement, optional=True)

        passed = {
            "title": title,
            "body": body,
            "buttons": buttons,
            "escape_result": escape_result,
            "escapable": escapable,
            "width": width,
            "max_height": max_height,
            "placement": placement,
            "fields": fields,
            "align_values": align_values,
        }
        for name, value in passed.items():
            if not isinstance(value, _NotPassed):
                setattr(self, name, value)
        # What's passed is checked now; a subclass's own (a class attribute,
        # or a property reading what its __init__ sets after this one) when
        # it's shown (_prepare).
        _check_shown(
            self.title if not isinstance(title, _NotPassed) else "",
            self.body if not isinstance(body, _NotPassed) else "",
            self.escapable if not isinstance(escapable, _NotPassed) else True,
        )
        # A subclass's own fields too: the form is built from them now.
        _check_parts(self.fields, self.buttons if not isinstance(buttons, _NotPassed) else ())
        if values is not None and not isinstance(values, Mapping):
            raise TypeError(
                f"Dialog values must be a mapping of field keys to values (or None), got {values!r}"
            )
        _check_sizes(self)
        # Not an attribute: one named values would hide the values property.
        self._start_values = values
        # One control per field, holding its value (values) until the next
        # show starts a new form.
        self._form = self._new_form()
        # The scrollbars of the widgets in the body as last built: drawn only
        # while there's something for them to scroll (_content()).
        self._scrollbars: list[OverflowScrollbar] = []

        # The show under way (in any session) until its cleanup is done.
        self._opening: Opening | None = None
        self._manager: DialogManager | None = None
        # A callable body that failed is logged once (_drawn_body).
        self._body_failed = False
        # The placement this dialog is (or was last) shown with, resolved by
        # DialogManager; _content() lays the fields out for it.
        self._placement: Placement = "box"

    def build_body(self) -> AnyContainer:
        """
        Build the dialog body.

        Default: ``body`` itself if it's a container, otherwise ``body``
        shown as text in a Label. Override for custom content. The fields,
        if any, are shown under it.
        """
        body = self.body
        if is_container(body):
            return body
        if callable(body):
            return Label(text=lambda: self._drawn_body(body))
        if isinstance(body, tuple):
            # Pairs, checked: a Label draws only a list.
            return Label(text=FormattedText(body))
        return Label(text=cast("AnyFormattedText", body))

    def _drawn_body(self, body: Callable[[], Any]) -> AnyFormattedText:
        """A callable body's text: "" when what it returns isn't text, or
        it raises (logged once per dialog), since either raised at every
        redraw."""
        try:
            return drawn_text(body(), "a callable Dialog body must return")
        except Exception:
            if not self._body_failed:
                self._body_failed = True
                logger.exception("Dialog %r: its callable body failed; it's drawn as empty", self.title)
            return ""

    @property
    def values(self) -> dict[str, Any]:
        """Each field's current value by key, in field order ({} without
        fields): the starting values before the dialog is shown, what the
        fields hold while it is, and what they held when it closed. Read it
        from a button handler to return it."""
        return self._form.values

    def _new_form(self) -> _Form:
        """A form of the fields, each starting at its value in ``values=``
        (when the mapping has its key), else at its default."""
        start = self._start_values or {}
        return _Form([
            _started(field, start[field.key])
            if isinstance(field, Field) and field.key in start else field
            for field in self.fields
        ])

    def _content(self) -> tuple[Container | None, Container | None]:
        """What a presenter shows between the title and the buttons, and
        where the cursor starts in it when no button asks for it.

        The content: the body (unless it's an empty text body), then the
        fields laid out for the placement; None for neither. The start: the
        first thing in the body that takes focus, else the first field's
        start (a radio list's picked option); None for neither.
        """
        _check_align_values(self.align_values)
        body = to_container(self.build_body()) if self._has_body() else None
        body_stops = focusable_windows(body) if body is not None else []
        # A widget in the body shows its own scrollbar only when it scrolls
        # itself: one in a body that scrolls gets all its rows.
        self._scrollbars = overflow_scrollbars(body) if body is not None else []
        # A ChoiceField with nothing else to focus: Enter on an option picks
        # it and accepts the dialog.
        self._form.set_alone(not body_stops, self._accept_choice)
        fields = self._form.container(self._placement, self.align_values)
        start = body_stops[0] if body_stops else self._form.start()
        if fields is None:
            return body, start
        if self._placement == "inline":
            return (fields if body is None else HSplit([body, fields])), start
        # A box: Tab walks the body's windows and the fields as groups.
        tabs = self._form.tab_bindings(
            lambda: focusable_windows(body) if body is not None else []
        )
        if body is None:
            # Empty, as the fields' own: no "Window too small" flash.
            return HSplit([fields], key_bindings=tabs, window_too_small=Window()), start
        return HSplit([body, fields], key_bindings=tabs), start

    def _screen_floats(self) -> list[Float]:
        """Floats the fields need over the whole screen while the dialog is
        open: each dropdown's menu."""
        return self._form.floats()

    def get_buttons(self) -> Sequence[ButtonConfig]:
        """
        Return the dialog's buttons.

        Default: ``buttons``. Override to compute them, e.g. with handlers
        bound to the instance.
        """
        return list(self.buttons)

    def set_result(self, value: Any) -> None:
        """
        Set the dialog result and close the dialog.

        Call this from button handlers to close the dialog
        and return a value. It answers the show that's open when it's
        called (none: it does nothing). From work a ``ButtonConfig``
        handler of an earlier show of this dialog started as an asyncio
        task (and the tasks it starts, asyncio.to_thread(), or a loop
        callback it registered: loop.call_later(), a future's
        add_done_callback()), it answers nothing (logged at debug level),
        so a check that finishes after the dialog closed can't answer its
        next show.

        A thread must not call this itself: post it to the loop with
        ``loop.call_soon_threadsafe(dialog.set_result, value)``. Called in
        the thread, it answers only when something else wakes the loop, and
        in asyncio's debug mode it raises RuntimeError there and the dialog
        can then not be answered, closed or cancelled. A result other work
        (a custom widget's own handler, a thread or run_in_executor(), even
        one a ButtonConfig handler starts) sets or posts answers whichever
        show is open; where a thread inherits its context (Python 3.14's
        ``-X thread_inherit_context=1``, the free-threaded build), a thread
        a handler starts, and a call_soon_threadsafe() it makes, answer
        nothing once the show has closed. An executor's threads keep the
        show that first started them, so a kept Dialog's later shows get no
        answer from them. Give such work a new Dialog each show.

        Args:
            value: The value to return from show_dialog().
        """
        earlier = innermost_opening_of(self)
        if earlier is not None and earlier is not self._opening:
            logger.debug(
                "Dialog %r: set_result() from work an earlier show of it "
                "started answers nothing",
                self.title,
            )
            return
        if self._opening is not None:
            self._opening.answer(value)

    def cancel(self) -> None:
        """
        Cancel the dialog and return escape_result.

        Convenience method for cancel buttons. Works whether or not the
        dialog is escapable.
        """
        self.set_result(self.escape_result)

    def _has_body(self) -> bool:
        """False for an empty text body: an inline dialog then skips the body row."""
        return type(self).build_body is not Dialog.build_body or self.body != ""

    def _is_editing(self) -> bool:
        """True while a field is being edited (a text field, an open menu):
        the cursor stays put meanwhile."""
        return self._form.is_editing()

    def _button_configs(self) -> list[ButtonConfig]:
        """get_buttons(), checked: every item must be a ButtonConfig.

        One check for every presentation, so a dialog built for 0.3 fails
        with a hint wherever it's shown.
        """
        configs = self.get_buttons()
        if isinstance(configs, str) or not isinstance(configs, Sequence):
            raise TypeError(f"get_buttons() must return a sequence of ButtonConfig, got {configs!r}")
        _check_button_items(configs, "get_buttons() must return")
        return list(configs)

    def _accept_choice(self) -> None:
        """Enter on a lone choice list, after it picks: click the first
        button, as Enter on it would; with no buttons, close with the pick.
        The buttons are read when pressed: they can be set after the dialog
        is laid out. If reading them raises, that's reported as a click's
        error is, and the dialog stays open."""
        try:
            configs = self._button_configs()
        except Exception as exc:
            self._report_button_error(exc)
            return
        if configs:
            self._click_handler(configs[0])()
        else:
            (pick,) = self.values.values()
            self.set_result(pick)

    def _click_handler(self, cfg: ButtonConfig) -> Callable[[], None]:
        """What clicking ``cfg`` does: run its handler, or close with its result.

        A handler that raises is logged with its traceback and reported as
        an error line; the dialog stays open and the session keeps running.
        """
        handler = cfg.handler
        # The opening this button belongs to: once its result is set, a
        # press read before the dialog came down (two Enters in one read)
        # does nothing; the handler doesn't run again.
        opening = self._opening

        def click() -> None:
            if opening is not None and not opening.is_open:
                return
            if handler is None:
                self.set_result(cfg.result)
                return
            try:
                result = handler() if opening is None else call_in(opening, handler)
                if inspect.isawaitable(result):
                    if hasattr(result, "close"):
                        result.close()
                    raise TypeError(
                        "button handler returned an awaitable; handlers "
                        "must be regular functions"
                    )
            except Exception as exc:
                self._report_button_error(exc)

        return click

    def _report_button_error(self, exc: Exception) -> None:
        """A button's click raised: logged with its traceback, and shown as
        an error line; the dialog stays open."""
        logger.error("Dialog button handler raised", exc_info=exc)
        if self._manager is not None:
            detail = format_exception_detail(exc)
            self._manager._session.add_error(f"Dialog button error: {detail}")

    def _prepare(self, manager: DialogManager, placement: Placement = "box") -> Opening:
        """Prepare the dialog for showing (called by DialogManager): the
        fields start afresh, from ``values=`` or their defaults. Returns
        the new opening."""
        _check_shown(self.title, self.body, self.escapable)
        _check_parts(self.fields, self.buttons)
        _check_sizes(self)
        self._placement = placement
        self._form = self._new_form()
        # Once nothing above can raise: a dialog that fails to prepare
        # keeps no manager.
        self._manager = manager
        self._opening = Opening(self, asyncio.get_running_loop())
        return self._opening


def _yes_no_dialog(
    title: str,
    text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
    yes_text: str = "Yes",
    no_text: str = "No",
    placement: Placement = "box",
    max_height: int | None = None,
) -> Dialog:
    """Yes/No confirmation: True or False; Escape returns False."""
    return Dialog(
        title,
        text,
        [ButtonConfig(yes_text, result=True), ButtonConfig(no_text, result=False)],
        escape_result=False,
        placement=placement,
        max_height=max_height,
    )


def _message_dialog(
    title: str,
    text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
    ok_text: str = "OK",
    placement: Placement = "box",
    max_height: int | None = None,
) -> Dialog:
    """A message with one button; returns None."""
    return Dialog(title, text, [ButtonConfig(ok_text)], placement=placement, max_height=max_height)


def _button_dialog(
    title: str,
    text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
    options: Sequence[str],
    placement: Placement = "box",
    max_height: int | None = None,
) -> Dialog:
    """One button per option, returning its text; Escape returns None."""
    options = _checked_options("button_dialog()", options)
    return Dialog(
        title,
        text,
        [ButtonConfig(option, result=option) for option in options],
        placement=placement,
        max_height=max_height,
    )


def _choice_dialog(
    title: str,
    text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
    options: Sequence[str],
    default: str | None = None,
    placement: Placement = "box",
    max_height: int | None = None,
) -> Dialog:
    """Pick one option; Cancel and Escape return None.

    Box: a choice list field with OK / Cancel: Enter on an option returns
    it, and OK returns the pick. Inline: one numbered action per option.
    Either way the cursor starts on ``default`` (the first option without
    one).
    """
    options = _checked_options("choice_dialog()", options)
    _check_default("choice_dialog()", default, options)
    if placement == "inline":
        return Dialog(
            title,
            text,
            [ButtonConfig(opt, result=opt, focused=opt == default) for opt in options],
            placement="inline",
            max_height=max_height,
        )

    # Alone in the dialog, Enter on an option picks it and presses OK.
    dialog = Dialog(
        title,
        text,
        fields=[ChoiceField("choice", "", options=options, default=default)],
        placement="box",
        max_height=max_height,
    )
    # Buttons set after construction: OK's handler needs the dialog itself.
    dialog.buttons = [
        ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values["choice"])),
        ButtonConfig("Cancel"),
    ]
    return dialog


def _checklist_dialog(
    title: str,
    text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
    options: Sequence[str],
    default: Sequence[str] = (),
    placement: Placement = "box",
    max_height: int | None = None,
) -> Dialog:
    """Check any number of options, one per line: OK returns the checked ones
    (in option order), Cancel and Escape None."""
    options = _checked_options("checklist_dialog()", options)
    default = _checked_defaults("checklist_dialog()", default, options)
    dialog = Dialog(
        title,
        text,
        fields=[ChecklistField("checked", "", options=options, default=default)],
        placement=placement,
        max_height=max_height,
    )
    # Buttons set after construction: OK's handler needs the dialog itself.
    dialog.buttons = [
        ButtonConfig("OK", handler=lambda: dialog.set_result(dialog.values["checked"])),
        ButtonConfig("Cancel"),
    ]
    return dialog


def _started(field: Field, value: object) -> Field:
    """``field`` starting at ``value``, from a dialog's ``values=``: checked
    as its default is."""
    try:
        return replace(field, default=value)
    except ValueError as exc:
        raise ValueError(f"{exc} (given by values=)") from None


def _check_shown(title: object, body: object, escapable: object) -> None:
    """A dialog's title is a str, its body text or a container, and
    escapable a flag: anything else failed each redraw, or did nothing."""
    if not isinstance(title, str):
        raise ValueError(f"Dialog title must be a str, got {title!r}")
    _check_body(body)
    check_flag("Dialog escapable", escapable)


def _check_sizes(dialog: Dialog) -> None:
    """A dialog's max_height is an int of at least 1 or None, its width one
    too or "full", and align_values one it takes: checked when it's made
    and again when it's shown (one set after failed at every redraw)."""
    check_count("Dialog max_height", dialog.max_height, 1, optional=True)
    width = dialog.width
    if not (
        width is None
        or width == "full"
        or (isinstance(width, int) and not isinstance(width, bool) and width >= 1)
    ):
        raise ValueError(f'Dialog width must be at least 1, "full" or None, got {width!r}')
    _check_align_values(dialog.align_values)


def _check_parts(fields: object, buttons: object) -> None:
    """A dialog's fields and buttons are sequences (of fields: _Form checks
    each's class; of ButtonConfigs): TypeError naming the part. A generator
    of fields was used up by the first form, and showed an empty one."""
    if isinstance(fields, str) or not isinstance(fields, Sequence):
        raise TypeError(f"Dialog fields must be a sequence of fields, got {fields!r}")
    if isinstance(buttons, str) or not isinstance(buttons, Sequence):
        raise TypeError(f"Dialog buttons must be a sequence of ButtonConfig, got {buttons!r}")
    _check_button_items(buttons, "Dialog buttons must be")


def _check_button_items(buttons: Sequence[object], lead: str) -> None:
    """Each of ``buttons`` is a ButtonConfig: TypeError led by ``lead``, with
    a hint for a dialog built for 0.3."""
    for cfg in buttons:
        if not isinstance(cfg, ButtonConfig):
            raise TypeError(
                f"{lead} ButtonConfig items; got {type(cfg).__name__}. Use "
                "ButtonConfig(label, handler=...) instead of (label, handler)."
            )


def _check_body(body: object) -> None:
    """A dialog's body is text (formatted text, or a callable returning
    it) or a prompt_toolkit container: anything else failed each redraw.
    Formatted text is checked as add_response() checks it, so a style
    prompt_toolkit can't use (an ANSI color over 255) is refused here."""
    if body is None or isinstance(body, str) or callable(body) or is_container(body):
        return
    # HTML, ANSI, or (style, text) pairs (a handler may follow the text).
    if hasattr(body, "__pt_formatted_text__") or (
        isinstance(body, (list, tuple)) and all(isinstance(pair, tuple) for pair in body)
    ):
        checked_fragments(body, "Dialog body must be")
        return
    raise ValueError(
        "Dialog body must be text (str, HTML, ANSI, FormattedText) or a "
        f"prompt_toolkit container, got {body!r}"
    )


def _add_again(kb: KeyBindings, binding: Binding) -> None:
    """Add ``binding`` to ``kb`` again, as it was: last."""
    kb.add(
        *binding.keys,
        filter=binding.filter,
        eager=binding.eager,
        is_global=binding.is_global,
        save_before=binding.save_before,
        record_in_macro=binding.record_in_macro,
    )(binding.handler)


def _nothing_to_focus(dialog: Dialog) -> str:
    return (
        f"Dialog {dialog.title!r} has nothing to focus: give it a "
        "button (buttons=[ButtonConfig(...)]), fields, or a focusable body."
    )


class DialogManager:
    """
    Opens and closes dialogs within a ThinkingPromptSession.

    One dialog at a time: it claims the slot, waits for the result (cancelled
    if the app exits) and always restores focus to the prompt. Drawing is
    delegated to a presenter picked by the dialog's placement: BoxPresenter
    floats a framed dialog over the layout, InlinePresenter fills the
    layout's inline slot.

    The DialogManager is created lazily by ThinkingPromptSession
    when dialogs are first used.
    """

    def __init__(self, session: ThinkingPromptSession) -> None:
        self._session = session
        # The open dialog's opening (None: no dialog is open).
        self._opening: Opening | None = None
        # The app's own timeoutlen and ttimeoutlen, put back when the
        # dialog closes if they're still the dialog's; and the timeoutlen
        # the dialog set last (_key_pressed). One the app set during the
        # show is its own: it stays.
        self._app_timeoutlen = 0.0
        self._app_ttimeoutlen = 0.0
        self._timeoutlen = 0.0
        self._injected = False
        self._merged = False  # the dialogs' bindings merged with an app's own
        self._box = BoxPresenter(session)
        self._inline = InlinePresenter()

        # Create and register key bindings
        self._key_bindings = self._create_key_bindings()

    @property
    def inline_view(self) -> InlineView | None:
        """The open inline dialog, if any: the session's inline slot shows it."""
        return self._inline.view

    def box_rows(self, width: int, max_rows: int) -> int:
        """Rows the open box dialog takes; 0 when none is open. The session's
        inline slot reserves them."""
        return self._box.rows(width, max_rows)

    def _create_key_bindings(self) -> KeyBindings:
        """Escape and Ctrl+C, and the keys that scroll a body that doesn't
        fit: PgUp/PgDn, and in a box whose body is text also ↑↓ (its buttons
        use ←→ and Tab; with fields, ↑↓ scroll on the way between them:
        RowNavigator.step; on a widget, past its first and last lines:
        ScrollRegion.scrolls_past)."""
        kb = KeyBindings()

        @kb.add("escape", Keys.Any, filter=Condition(self._alt_key))
        def alt_key(event: Any) -> None:
            """Alt+arrow (Escape and an arrow read together, as xterm sends
            it) where nothing binds it: ignored, not read as Escape and an
            arrow (Escape closed the dialog)."""

        @kb.add("escape", filter=Condition(lambda: self._opening is not None))
        def handle_escape(event: Any) -> None:
            opening = self._opening
            dialog = opening.dialog if opening is not None else None
            if dialog is not None and dialog.escapable:
                dialog.set_result(dialog.escape_result)

        # Ctrl+C (SIGINT while the session prints) closes the dialog as
        # Escape does, one that ignores Escape too: the query awaiting it
        # gets escape_result and goes on, and a second Ctrl+C, at the
        # prompt, stops it. After the session's own Ctrl+C in
        # app.key_bindings (_put_key_bindings_last), so it wins while a
        # dialog is open. One handler for each key: _put_key_bindings_last
        # moves bindings by their handler, and with one handler for both
        # it kept only the second.
        def add_ctrl_c(key: str) -> None:
            @kb.add(key, filter=Condition(lambda: self._opening is not None))
            def handle_ctrl_c(event: Any) -> None:
                opening = self._opening
                if opening is not None:
                    opening.dialog.set_result(opening.dialog.escape_result)

        add_ctrl_c("c-c")
        add_ctrl_c("<sigint>")

        overflows = Condition(self._overflows)
        text_box = Condition(lambda: self._box.view is not None and self._box.view.text_only)

        @kb.add("pageup", filter=overflows)
        def page_up(event: Any) -> None:
            self._scroll(pages=-1)

        @kb.add("pagedown", filter=overflows)
        def page_down(event: Any) -> None:
            self._scroll(pages=1)

        # A box's text body has no cursor to move: ↑↓ scroll it. Inline,
        # ↑↓ are the cursor's: RowNavigator's own up/down, bound on the
        # dialog's container, outrank these app-level bindings anyway.
        @kb.add("up", filter=overflows & text_box)
        def line_up(event: Any) -> None:
            self._scroll(lines=-1)

        @kb.add("down", filter=overflows & text_box)
        def line_down(event: Any) -> None:
            self._scroll(lines=1)

        # A widget in the body that moves its own cursor (a RadioList, a
        # TextArea) keeps ↑↓, but past its first and last lines they read
        # the text around it, as around a field. Eager: they outrank the
        # widget's own keys, which are closer to the cursor.
        @kb.add("up", filter=Condition(lambda: self._scrolls_past(-1)), eager=True)
        def past_up(event: Any) -> None:
            self._scroll_past(-1)

        @kb.add("down", filter=Condition(lambda: self._scrolls_past(1)), eager=True)
        def past_down(event: Any) -> None:
            self._scroll_past(1)

        return kb

    def _widget(self) -> tuple[ScrollRegion, Window] | None:
        """The open dialog's region and the window with the cursor, when
        that's a widget in the region that moves its own cursor: neither
        one of the fields' rows nor a field being edited."""
        region = self._region()
        opening = self._opening
        if opening is None or region is None or opening.dialog._form.is_editing():
            return None
        layout = get_app().layout
        window = layout.current_window
        if isinstance(window.content, RowControl) or enclosing_region(layout, window) is not region:
            return None
        return region, window

    def _scrolls_past(self, step: int) -> bool:
        widget = self._widget()
        return widget is not None and widget[0].scrolls_past(widget[1], step)

    def _scroll_past(self, step: int) -> None:
        widget = self._widget()
        if widget is not None:
            widget[0].scroll_past(widget[1], step)

    def _region(self) -> ScrollRegion | None:
        """The open dialog's body region (box or inline); None when no
        dialog is open."""
        if self._box.view is not None:
            return self._box.view.region
        if self._inline.view is not None:
            return self._inline.view.region
        return None

    def _overflows(self) -> bool:
        region = self._region()
        return self._opening is not None and region is not None and region.overflows

    def _scroll(self, *, lines: int = 0, pages: int = 0) -> None:
        region = self._region()
        if region is not None:
            region.scroll(lines)
            region.page(pages)

    def _alt_key(self) -> bool:
        """Whether the keys being read are an Alt+arrow: Escape and a key
        that can't be typing (_ALT_KEYS) read with it, a dialog open.
        Escape alone (the start of one, waiting for the rest) counts, so
        the arrow can come."""
        if self._opening is None:
            return False
        keys = self._session.app.key_processor.key_buffer
        return len(keys) < 2 or keys[1].key in _ALT_KEYS

    def _drop_pending_keys(self) -> None:
        """Keys pressed before the dialog existed aren't for it, and keys
        pressed for it aren't for the prompt: drop the ones still on their
        way, as it opens and as it closes. The terminal holds a lone Escape
        (the app's ttimeoutlen, 0.5 s at the prompt, 0.05 s at a dialog),
        and the key processor then waits for the key of an Alt key: an
        Escape pressed at the prompt just before closed the dialog, and one
        pressed just before code closed a dialog made the prompt's next key
        an Alt key. Replies to the renderer's cursor requests go on."""
        app = self._session.app
        processor = app.key_processor
        # The processor's keys came first (an Escape it holds for an Alt key).
        pending = [*processor.key_buffer, *app.input.flush_keys()]
        processor.key_buffer.clear()  # the processor's own list: cleared in place
        replies = [press for press in pending if press.key == Keys.CPRResponse]
        if replies:
            processor.feed_multiple(replies)
            processor.process_keys()

    def _key_pressed(self, key_processor: Any) -> None:
        """After each key: unless it scrolled the body past the cursor
        (PgUp/PgDn, ↑↓ on the way to a field), the body follows the cursor
        again, so any other key brings the cursor back into view. Also the
        wait for the rest of a binding: short after an Escape (the start of
        an Alt key), the app's own after any other key, so two-key bindings
        aren't cut short (one the app set since the last key is its own
        from now on). And whether a field edit is on top."""
        app = self._session.app
        if app.timeoutlen != self._timeoutlen:
            self._app_timeoutlen = app.timeoutlen
        keys = key_processor.key_buffer
        self._timeoutlen = (
            _DIALOG_TIMEOUTLEN if keys and keys[0].key == Keys.Escape
            else self._app_timeoutlen
        )
        app.timeoutlen = self._timeoutlen
        opening = self._opening
        if opening is not None:
            opening.follow_edit()
        region = self._region()
        if region is not None:
            region.settle()

    def _put_key_bindings_last(self) -> None:
        """Put the dialogs' bindings last among the app's own, at each show:
        of two bindings for one key the later wins, so a dialog's keys come
        before ones the app added since (an Escape it bound at the prompt
        no longer closed a dialog). App-level, so they're found from any
        focus: a box dialog's frame is modal, and container bindings
        outside it aren't. app.key_bindings stays a KeyBindings an app can
        add to (the README's Stability promises it); one an app replaced
        with something else is merged with them, once."""
        app_kb = self._session.app.key_bindings
        if isinstance(app_kb, KeyBindings):
            for binding in self._key_bindings.bindings:
                if any(b.handler is binding.handler for b in app_kb.bindings):
                    app_kb.remove(binding.handler)
                _add_again(app_kb, binding)
            # The session's key gate comes after them, last within
            # app.key_bindings: of two eager bindings ranked alike the
            # later wins. Eager, it outranks every non-eager binding and
            # the app's other Keys.Any bindings; an eager binding on a
            # named key still outranks it (prompt_toolkit ranks Keys.Any
            # bindings below named ones), and so does a focused widget's
            # eager Keys.Any binding (its bindings come after the app's).
            gate = self._session._gate_handler
            found = next((b for b in app_kb.bindings if b.handler is gate), None)
            if found is not None:
                app_kb.remove(gate)
                _add_again(app_kb, found)
        elif app_kb is None:
            self._session.app.key_bindings = self._key_bindings
        elif not self._merged:
            self._session.app.key_bindings = merge_key_bindings([app_kb, self._key_bindings])
            self._merged = True

    def _inject_float_container(self) -> None:
        """Install the session's float layer (box dialogs, and any open
        dialog's own floats such as a dropdown's menu), once."""
        if self._injected:
            return

        self._box.install()

        self._injected = True

    def _drawn_as_itself(self) -> bool:
        """Whether the last render drew the open dialog itself: at least one
        of its focusable windows. Neither a box's "Terminal too small"
        notice nor prompt_toolkit's "Window too small" draws them: with no
        room for an inline dialog, the latter replaces the layout that
        holds it, not just the dialog."""
        if self._box.view is not None:
            container = to_container(self._box.view.widget)
        elif self._inline.view is not None:
            container = self._inline.view.container
        else:
            return False
        visible = set(self._session.app.layout.visible_windows)
        return any(window in visible for window in focusable_windows(container))

    def _after_render(self, _app: object) -> None:
        """After a draw: whether the open dialog was drawn as itself, or
        something else in its place (its quiet time, see Opening), and
        whether a field edit is on top (an edit an Escape ended); draw
        again if it changed whether a widget in the open dialog's body has
        something to scroll (OverflowScrollbar)."""
        opening = self._opening
        if opening is None:
            return
        if opening.is_open:
            opening.drawn(itself=self._drawn_as_itself())
            opening.follow_edit()
        if not all(bar.settled() for bar in opening.dialog._scrollbars):
            self._session.app.invalidate()

    async def show(self, dialog: Dialog) -> Any:
        """
        Show a dialog and wait for result.

        Args:
            dialog: The Dialog to show.

        Returns:
            The result value set by the dialog (via button click, Escape or
            Ctrl+C).

        Raises:
            RuntimeError: If the session isn't running (not started yet, or
                ended): only the running app can answer a dialog, so it
                would wait forever. Also if a dialog is already being
                shown: a second one would orphan the first one's result
                future, leaving its awaiter hung forever; or this dialog is
                open or closing in another session (its result is one
                show's). And when awaited on another event loop than the
                session's (a thread's own): nothing would wake it.
            EOFError: If the app exits while the dialog is open (e.g. one
                opened from a background task). A dialog the running query
                awaits, itself or through the tasks it awaits, is cancelled
                with it instead: the app stopping cancels the query.
            TypeError: If ``dialog`` isn't a Dialog, or its fields or
                buttons aren't a sequence of fields or of ButtonConfigs.
            ValueError: If the dialog has nothing focusable (e.g. no buttons
                and a text body), its placement isn't 'box' or 'inline', a
                subclass's own title, body or escapable isn't one it takes,
                or a value ``values=`` gives a field isn't one it takes.

        Whatever the dialog raises while being built or opened, the
        manager is left closed, so later dialogs can still be shown.
        """
        if not isinstance(dialog, Dialog):
            if isinstance(dialog, type) and issubclass(dialog, Dialog):
                raise TypeError(
                    f"show_dialog() takes a Dialog instance, got the class "
                    f"{dialog.__qualname__}: call it, e.g. "
                    f"show_dialog({dialog.__qualname__}())."
                )
            t = type(dialog)
            name = t.__qualname__ if t.__module__ == "builtins" else f"{t.__module__}.{t.__qualname__}"
            raise TypeError(
                f"show_dialog() takes a thinking_prompt.Dialog, got {name}. "
                "(DialogConfig was removed in 0.4: use Dialog(title, body, "
                "buttons, ...).)"
            )

        # Only the running app can answer a dialog (its buttons and Escape
        # are key bindings). prompt_toolkit sets app.future for the length
        # of a run, so it also tells us when the app exits.
        app_done = self._session.app.future
        if not self._session.app.is_running or app_done is None or app_done.done():
            raise RuntimeError(
                "show_dialog() needs a running session: call it inside "
                "`async with session:`, or while run() or run_async() is "
                "running, e.g. from an input handler."
            )

        self._session._check_loop("A dialog")

        placement = (
            dialog.placement if dialog.placement is not None
            else self._session.dialog_placement
        )
        check_placement(placement)

        if self._opening is not None:
            raise RuntimeError(
                "A dialog is already being shown: one at a time. Wait for "
                "it to close before showing another one (tasks that may "
                "ask at the same moment can share an asyncio.Lock)."
            )
        if dialog._opening is not None and dialog._opening.state is not State.EXITED:
            # Its result belongs to one opening, until that has exited: shown
            # twice (on two sessions, or while the last is closing), an
            # answer to one would reach the other. One that has exited is
            # none: a copy.copy() of the dialog taken while it was open
            # keeps it.
            raise RuntimeError(
                "This dialog is still open or closing in another session: "
                "one opening at a time. Wait for its show_dialog() to "
                "return, or show a Dialog of its own."
            )

        self._inject_float_container()
        self._put_key_bindings_last()

        # The opening claims the slot. Everything after runs under the
        # finally below: if building or focusing the dialog raises (a bug
        # in a custom build_body, nothing focusable), the manager must not
        # be left believing a dialog is open — it would refuse every later
        # one.
        opening = dialog._prepare(self, placement)
        self._opening = opening
        self._session._gate.forget()
        timeouts_set = False
        try:
            target: AnyContainer | None
            if placement == "box":
                box = self._box.open(dialog)
                # A ButtonConfig(focused=True) button, else where the body's
                # cursor starts (its first focusable window, else the first
                # field; a radio list's picked option), else the widget's
                # first focusable element (a button).
                target = box.initial_focus or box.widget
            else:
                target = self._inline.open(dialog, self._box.root).focus

            self._app_timeoutlen = self._timeoutlen = self._session.app.timeoutlen
            self._app_ttimeoutlen = self._session.app.ttimeoutlen
            # From the next read on: an Escape held from before the open is
            # dropped just below.
            self._session.app.ttimeoutlen = _DIALOG_TTIMEOUTLEN
            timeouts_set = True
            self._drop_pending_keys()
            key_processor = self._session.app.key_processor
            key_processor.after_key_press += self._key_pressed
            if target is None:
                raise ValueError(_nothing_to_focus(dialog))
            try:
                self._session.app.layout.focus(target)
            except ValueError as exc:
                raise ValueError(_nothing_to_focus(dialog)) from exc
            self._session.app.invalidate()

            # Wait for result. If the app exits first, nobody can answer the
            # dialog any more, and the awaiter mustn't wait forever. The app
            # stopping cancels the running query, whatever it awaits (its
            # follow-up prompt_async() too): cancelled now, the query takes
            # a dialog it awaits, itself or through the tasks it awaits,
            # with it. A dialog the cancel doesn't reach gets EOFError, as
            # prompt_async() would: nothing cancelled its awaiter.
            def abandon(_app_done: object) -> None:
                if opening.future.done():
                    return
                self._session._cancel_query()
                if not opening.future.done():
                    opening.future.set_exception(EOFError())

            app_done.add_done_callback(abandon)
            try:
                result = await opening.future
            finally:
                app_done.remove_done_callback(abandon)
        finally:
            # (Removing a handler that was never added does nothing.)
            self._session.app.key_processor.after_key_press -= self._key_pressed
            if timeouts_set:
                # Each only if it's still the dialog's: one the app set
                # during the show (a button's handler) stays.
                app = self._session.app
                if app.timeoutlen == self._timeoutlen:
                    app.timeoutlen = self._app_timeoutlen
                if app.ttimeoutlen == _DIALOG_TTIMEOUTLEN:
                    app.ttimeoutlen = self._app_ttimeoutlen
            # The slot and the dialog are free first: if taking it down
            # raises, later dialogs (this one too) can still be shown.
            opening.exit()
            self._opening = None
            if dialog._opening is opening:
                dialog._opening = None
                dialog._manager = None
            self._session._gate.forget()
            try:
                # A key still on its way isn't for the prompt: an Escape
                # the input's parser or the key processor holds (pressed
                # just before code set the result) would make the next key
                # an Alt key there (Alt+Enter sent the draft), or reach it
                # as a key and end its Enter hold.
                self._drop_pending_keys()
            except Exception:
                logger.debug("Dropping a closing dialog's pending keys failed", exc_info=True)
            try:
                # Hide the dialog and give the prompt its focus back.
                self._box.close()
                self._inline.close()
                self._session.app.layout.focus(self._session._default_buffer)
                self._session.app.invalidate()
            finally:
                # The prompt starts its phases over, Enter waits (G9), after
                # a dialog the user saw, or whose notice they saw (and
                # dismissed): not one never drawn at all (its build raised,
                # or it was answered before its first draw).
                if opening.ever_shown or opening.notice_shown:
                    self._session._prompt.reenter()

        return result

"""
ThinkingPromptSession - A chat-like interface with thinking box.

This module provides a PromptSession-like interface that adds a thinking box
above the input. The thinking box appears when processing user input and
can be expanded to show all of its content.
"""
from __future__ import annotations

import asyncio
import contextvars
import ctypes
import logging
import os
import select
import sys
from collections import deque
from collections.abc import AsyncIterator, Callable, Container, Coroutine, Iterable, Sequence
from contextlib import asynccontextmanager, suppress
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    TypeVar,
    cast,
)

if TYPE_CHECKING:
    from .dialog import Dialog, DialogManager
    from .thinking_box import ThinkingBox
    from .types import ContentCallback, ContentFormat, InputHandler, Overflow

from prompt_toolkit.application import Application, get_app, run_in_terminal
from prompt_toolkit.application.current import get_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import Condition, has_focus, is_done
from prompt_toolkit.formatted_text import (
    ANSI,
    HTML,
    AnyFormattedText,
    FormattedText,
    fragment_list_to_text,
    to_formatted_text,
)
from prompt_toolkit.formatted_text.base import OneStyleAndTextTuple
from prompt_toolkit.history import History, InMemoryHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import AnyContainer, ConditionalContainer, DynamicContainer, Window
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.styles import BaseStyle, DynamicStyle, Style, merge_styles

from ._scopes import KeyGate, PromptScope, Scope, context_without_scopes
from ._text import checked_fragments, drawn_text, format_exception_detail
from .app_info import AppInfo
from .display import Display
from .frames import POLL_INTERVAL, FrameScheduler
from .layout import create_layout
from .manager import ThinkingBoxManager
from .resize import ResizeRepaint
from .rich_utils import _is_rich_renderable
from .spinner import Spinner
from .styles import ThinkingPromptStyles, resolve_theme
from .types import (
    InputWhileBusy,
    Placement,
    check_choice,
    check_count,
    check_expand_key,
    check_flag,
    check_input_while_busy,
    check_placement,
    check_text,
)

logger = logging.getLogger(__name__)

# Set in the foreground query's context, so the tasks it starts (wait_for()
# before 3.12, gather(), create_task()) inherit it: see _in_query.
_QUERY_MARK: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "thinking_prompt_query", default=None
)

# on_input() returns the handler it registers with its own type.
_HandlerT = TypeVar("_HandlerT", bound="InputHandler")
_T = TypeVar("_T")

def _check_shown_text(name: str, value: object, *, rich: bool = False) -> None:
    """``value`` is text the session draws (the prompt, the status): a str,
    formatted text, a callable returning it (checked when drawn), None, or
    with ``rich`` a Rich renderable. Raise ValueError naming ``name``:
    anything else raised at every redraw."""
    if value is None or isinstance(value, str) or callable(value):
        return
    if rich and _is_rich_renderable(value):
        return
    if hasattr(value, "__pt_formatted_text__") or isinstance(value, (list, tuple)):
        checked_fragments(value, f"{name} must be")
        return
    kinds = "a str, formatted text (HTML, ANSI, FormattedText) or a callable returning it"
    if rich:
        kinds += ", or a Rich renderable"
    raise ValueError(f"{name} must be {kinds}, got {value!r}")


def _keys_waiting(inp: Input) -> bool:
    """Whether ``inp`` holds keys nobody has read yet, as when they were
    typed before the app started reading it. False when that can't be told
    (an input with no descriptor or handle)."""
    try:
        if sys.platform == "win32":
            # Only Windows inputs have a handle (an Input in general
            # doesn't: AttributeError, below).
            return _console_keys_waiting(cast("Any", inp).handle)
        ready, _, _ = select.select([inp.fileno()], [], [], 0)
        return bool(ready)
    except Exception:
        return False


# The console input records looked at: a key press among the first ones.
_PEEKED_RECORDS = 64
_KEY_EVENT = 1


def _console_keys_waiting(handle: Any) -> bool:
    """Windows: whether a key press waits on ``handle``, a console's input
    handle or a pipe input's event. A console's is signaled by any record
    waiting, a key's release too (the Enter that started the app leaves
    one), or focus moving, and prompt_toolkit reads only key presses as
    keys; a pipe input's event is signaled by keys."""
    from ctypes import byref
    from ctypes.wintypes import DWORD

    from prompt_toolkit.win32_types import INPUT_RECORD

    kernel32 = cast("Any", ctypes).windll.kernel32
    if kernel32.WaitForSingleObject(handle, 0) != 0:
        return False
    records = (INPUT_RECORD * _PEEKED_RECORDS)()
    count = DWORD(0)
    if not kernel32.PeekConsoleInputW(handle, records, _PEEKED_RECORDS, byref(count)):
        return True  # not a console's: a pipe input's event
    return _key_pressed(records[: count.value], _win32_keycodes())


def _win32_keycodes() -> Container[int]:
    """The virtual key codes prompt_toolkit reads as keys of their own (an
    arrow, F1) when the key has no character."""
    if sys.platform == "win32":
        from prompt_toolkit.input.win32 import ConsoleInputReader

        return ConsoleInputReader.keycodes
    return ()


def _key_pressed(records: Iterable[Any], keycodes: Container[int]) -> bool:
    """Whether console input ``records`` hold a key press prompt_toolkit
    reads as a key: one with a character, or a key in ``keycodes``. A
    key's release, a modifier pressed alone (Alt, from Alt+Tab) or focus
    moving is none."""
    return any(
        record.EventType == _KEY_EVENT
        and record.Event.KeyEvent.KeyDown
        and (record.Event.KeyEvent.uChar.UnicodeChar != "\x00" or record.Event.KeyEvent.VirtualKeyCode in keycodes)
        for record in records
    )


def _note(content: object, takes: str) -> str | FormattedText:
    """A system, error, warning or success line's content: a str, or
    formatted text checked (see checked_fragments)."""
    return content if isinstance(content, str) else checked_fragments(content, takes)


# Reverse video on what shows the cursor in a list or a dialog, for 1-bit
# rendering (see ThinkingPromptSession._theme_style), after the theme.
_ONE_BIT_SELECTIONS = Style.from_dict({
    "completion-menu.completion.current": "reverse",
    "completion-menu.meta.completion.current": "reverse",
    "field-dropdown-selected": "reverse",
    "button.focused": "bold reverse",
    "scrollbar.button": "reverse",
})


class _RoomControl(UIControl):
    """Blank content whose menu position is its top-left corner, which a
    float attached to the window can use as its anchor."""

    def __init__(self) -> None:
        # (render_counter, rows) of the last draw: whether the room got its
        # rows in this render.
        self.drawn: tuple[int, int] | None = None

    def create_content(self, width: int, height: int) -> UIContent:
        self.drawn = (get_app().render_counter, height)
        # The first line holds a space: an empty one maps no position to the screen.
        return UIContent(
            get_line=lambda i: [("", " ")] if i == 0 else [],
            line_count=height,
            menu_position=Point(x=0, y=0),
        )


class ThinkingPromptSession:
    """
    A chat-like prompt session with a thinking box.

    This class provides a prompt interface similar to PromptSession but with
    additional features:
    - A thinking box that appears above the input during processing
    - Expand/collapse of thinking boxes (Ctrl+T by default)

    The handler decides whether to show a thinking box: start one with
    start_thinking() or the thinking() context manager, and write to it.

    Attributes:
        app: The prompt_toolkit Application the session runs, for what the
            session doesn't cover (e.g. app.invalidate()). Its layout is
            the session's own, and can change in any release, save two
            ways in: app.key_bindings is a KeyBindings your own keys can
            be added to, and app.layout.get_buffer_by_name(DEFAULT_BUFFER)
            is the input line.

    Example:
        app_info = AppInfo(name="MyApp", version="1.0.0")
        session = ThinkingPromptSession(app_info=app_info)

        @session.on_input
        async def handle(user_input: str):
            if not user_input.strip():
                return

            async with session.thinking() as box:
                box.append("Processing...\\n")
                await asyncio.sleep(1)
                box.append("Done!\\n")

            session.add_response(f"Echo: {user_input}")

        await session.run_async()
    """

    # Status hints shown when Enter is refused because nobody awaits input:
    # while a query runs, which Ctrl+C cancels (Ctrl+D says so too), and
    # while the loop is busy outside one, where Ctrl+C has no query to cancel
    # (Ctrl+C and Ctrl+D say so too).
    _BUSY_STATUS = "Busy — press Ctrl+C to cancel"
    _BUSY_NO_QUERY_STATUS = "Busy"
    # Status hints shown when Ctrl+C at an idle prompt finds nothing to stop
    # (it never exits), and when it leaves live tasks' boxes.
    _IDLE_STATUS = "Nothing to stop — Ctrl+D exits"
    _BACKGROUND_STATUS = "Background work is running — Ctrl+D exits"
    # The most rows the queued lines take under the prompt.
    _MAX_QUEUED_ROWS = 3

    def __init__(
        self,
        message: AnyFormattedText = ">>> ",
        *,
        app_info: AppInfo | None = None,
        theme: str | ThinkingPromptStyles | None = None,
        history: History | None = None,
        completer: Completer | None = None,
        complete_while_typing: bool = False,
        completions_menu_height: int = 5,
        enable_status_bar: bool = True,
        status_text: AnyFormattedText = "Ctrl+C: cancel | Ctrl+D: exit",
        expand_key: str = "c-t",
        thinking_max_lines: int = 15,
        thinking_title: str = "Thinking",
        thinking_border: bool = True,
        spinner: Spinner | None = Spinner.DOTS,
        spinner_position: Literal["before", "after"] = "before",
        echo_input: bool = True,
        thinking_echo: bool = True,
        transcript_limit: int | None = None,
        dialog_placement: Placement = "box",
        input_while_busy: InputWhileBusy = "refuse",
    ) -> None:
        """
        Initialize the ThinkingPromptSession.

        Args:
            message: The prompt message to display. Every other argument
                is keyword-only.
            app_info: The banner printed at startup (name, version, welcome
                message). None (default): no banner.
            theme: Theme name ('terminal', 'dark', 'light', 'mono') or a
                   ThinkingPromptStyles instance. Default: 'terminal', the
                   terminal's own colors.
            history: History object for input history.
            completer: Completer for input autocompletion.
            complete_while_typing: Show completions automatically while typing.
            completions_menu_height: Maximum height of completions dropdown menu.
            enable_status_bar: Whether to show status bar.
            status_text: Text to display in status bar: plain or formatted
                text, or a Rich renderable (see the status_text property).
            expand_key: Expands/collapses thinking boxes.
                Default: "c-t" (Ctrl+T). Not Ctrl+C, Ctrl+D or Enter: the
                session's own keys.
            thinking_max_lines: The rows a box shows collapsed, below its title,
                unless the box sets its own ``max_lines``. 0: its title line
                only, a processing indicator.
            thinking_title: Header title of boxes started without one.
                "" for none.
            thinking_border: Whether a box's header line has its border
                ("── ⠋ Thinking ───") or is just the spinner and the title
                ("⠋ Thinking"), unless the box says. Default: True.
            spinner: The thinking header's spinner: a preset such as
                ``Spinner.LINE``, your own ``Spinner(frames, interval=...)``,
                or None for none. Default: ``Spinner.DOTS``.
            spinner_position: The spinner "before" (default) or "after" the
                title.
            echo_input: Whether to echo user input to console before thinking.
            thinking_echo: Whether a finished box's text is printed to the
                console (and kept for repaints) or dropped, when its finish
                call doesn't say. Default: True.
            transcript_limit: Max transcript entries kept for repaints;
                             oldest trimmed. None = unbounded (default):
                             a repaint after a resize renders each
                             markdown answer again, about 2 ms each.
            dialog_placement: How dialogs are drawn unless they say otherwise:
                "box" (default) floats a framed dialog over the session;
                "inline" draws rows between the prompt and the status bar.
            input_while_busy: What Enter does while nobody is waiting in
                prompt_async() (a query runs): "refuse" (default) keeps
                the line in the prompt and says the session is busy;
                "queue" takes the line, shows it under the prompt, and
                prompt_async() returns it next. Up on an empty prompt
                takes the newest queued line back to edit. Lines typed
                before the app was up (typeahead) are kept in either mode.

        Raises:
            TypeError: If spinner isn't a Spinner or None, app_info an
                AppInfo or None, history a prompt_toolkit History or None,
                completer a prompt_toolkit Completer or None, or theme
                None, a str or a ThinkingPromptStyles.
            ValueError: If an option is out of range or of the wrong kind:
                thinking_max_lines isn't an int of at least 0,
                transcript_limit one of at least 0 (or None), or
                completions_menu_height one of at least 1; spinner_position isn't 'before' or
                'after', dialog_placement 'box' or 'inline', or
                input_while_busy 'refuse' or 'queue'; a flag
                (thinking_echo, thinking_border, echo_input,
                enable_status_bar, complete_while_typing) isn't True or
                False; expand_key isn't a key prompt_toolkit knows, or is
                Ctrl+C, Ctrl+D or Enter;
                thinking_title isn't a str; message or status_text isn't
                text (a str, formatted text or a callable returning it; for
                status_text a Rich renderable too); or theme= names an
                unknown theme, or has a field that isn't a style the
                session can use (named; see ThinkingPromptStyles).
        """
        for name, flag in (
            ("thinking_echo", thinking_echo),
            ("thinking_border", thinking_border),
            ("echo_input", echo_input),
            ("enable_status_bar", enable_status_bar),
            ("complete_while_typing", complete_while_typing),
        ):
            check_flag(name, flag)
        check_expand_key(expand_key)
        check_count("thinking_max_lines", thinking_max_lines, 0)
        check_count("transcript_limit", transcript_limit, 0, optional=True)
        check_count("completions_menu_height", completions_menu_height, 1)
        check_choice("spinner_position", spinner_position, ("before", "after"))
        if spinner is not None and not isinstance(spinner, Spinner):
            raise TypeError(f"spinner must be a Spinner or None, got {spinner!r}")
        if app_info is not None and not isinstance(app_info, AppInfo):
            raise TypeError(f"app_info must be an AppInfo or None, got {app_info!r}")
        if history is not None and not isinstance(history, History):
            raise TypeError(f"history must be a prompt_toolkit History or None, got {history!r}")
        if completer is not None and not isinstance(completer, Completer):
            raise TypeError(f"completer must be a prompt_toolkit Completer or None, got {completer!r}")

        _check_shown_text("message", message)
        _check_shown_text("status_text", status_text, rich=True)
        self._message = message
        self._app_info = app_info
        check_text("thinking_title", thinking_title)
        self._thinking_title = thinking_title
        check_placement(dialog_placement, name="dialog_placement")
        self._dialog_placement: Placement = dialog_placement
        check_input_while_busy(input_while_busy)
        self._input_while_busy: InputWhileBusy = input_while_busy
        # Lines Enter took while nobody waited for input ("queue"), oldest first.
        self._queued: deque[str] = deque()
        # Typeahead: the keys the terminal held from before the app started,
        # which it reads first. Its lines are kept for prompt_async()
        # whatever input_while_busy says; a Ctrl+D typed then makes
        # prompt_async() raise EOFError once they're read.
        self._typeahead = False
        self._typeahead_ending = False
        self._typed_eof = False

        # A fresh instance per session: a shared one would let a tweak to
        # one session's styles restyle every other session.
        self._styles = resolve_theme(theme) if theme is not None else ThinkingPromptStyles()
        # The theme's color depth as the session took it: a field changed on
        # session.styles shows once it's passed to set_theme() again.
        self._theme_depth = self._styles.color_depth

        # NO_COLOR is read once at construction (no-color.org: non-empty).
        self._no_color = bool(os.environ.get("NO_COLOR"))

        self._thinking_max_lines = thinking_max_lines
        self._enable_status_bar = enable_status_bar
        # The status as the app set it (status_text reads it back), and as
        # it's drawn: a Rich renderable is drawn as ANSI.
        self._status_set: Any = status_text
        self._status_text: AnyFormattedText = status_text
        # A status hint ("Busy", "Background work") is drawn in place of the
        # status until it's cleared, or until the app sets a status (see
        # _show_hint / _clear_hint / _status_now).
        self._hint: str | None = None
        # The callable status_text and message that last failed, by name:
        # each is logged once.
        self._failed_texts: dict[str, object] = {}
        self._echo_input = echo_input
        self._completer = completer
        self._complete_while_typing = complete_while_typing
        self._completions_menu_height = completions_menu_height

        # Convert styles dataclass to prompt_toolkit Style
        self._style = self._theme_style(self._styles)

        # Display handles all output to console and transcript
        self._display = Display(
            get_style=lambda: self._style,
            thinking_styles=self._styles,
            get_color_depth=self._effective_color_depth,
            transcript_limit=transcript_limit,
            get_width=lambda: self.app.output.get_size().columns,
        )

        self._expand_key = expand_key

        # Redraws on demand: writes redraw now, animations ask for their
        # next frame; nothing redraws on a timer (see _create_application).
        self._frames = FrameScheduler(lambda: self.app.invalidate())
        # A repaint once the terminal stops changing size (see resize.py).
        self._resizes = ResizeRepaint(self._repaint_after_resize)

        # Thinking box manager: the boxes on screen, and their echo when
        # they end. expand_key flows through to each box so the truncation
        # hint matches the key bound below in _create_key_bindings.
        self._manager = ThinkingBoxManager(
            self._display,
            default_max_lines=thinking_max_lines,
            expand_key=self._expand_key,
            frames=self._frames,
            thinking_echo=thinking_echo,
            spinner=spinner,
            spinner_position=spinner_position,
            border=thinking_border,
        )

        # Input history (for up/down arrow)
        self._input_history = history if history is not None else InMemoryHistory()
        self._history_warned = False  # a failure to store a line was said

        # Input handler callback (can be set via @on_input decorator or run_async)
        self._input_handler: InputHandler | None = None

        # Pending input future for async handling
        self._pending_input: asyncio.Future[str] | None = None

        # The foreground query (a run_async handler's, or query()'s): the
        # task Ctrl+C cancels.
        self._foreground: asyncio.Task[Any] | None = None
        # The foreground query has been cancelled (see _cancel_query): it's
        # unwinding, and the session doesn't cancel it again.
        self._query_cancelled: bool = False
        # What the foreground query's context holds in _QUERY_MARK, and
        # whether a cancel ended boxes in it (its task or one it started):
        # "Operation cancelled..." waits for the query (see
        # _announce_task_cancel).
        self._query_mark: object | None = None
        self._query_cancel_owed: bool = False
        # The foreground query called exit(): the app stops when it ends
        # (see _run_query), and no input is read meanwhile.
        self._exit_after_query: bool = False
        # The tasks that opened boxes, each until it ends: its boxes end
        # with it (see _box_owner_ended). Of those, the ones a cancel ended
        # a thinking() block of while other boxes of theirs stay open: the
        # "Operation cancelled..." line waits for those to end too, and is
        # said only if the cancel ends the task (it may catch it).
        self._box_owners: set[asyncio.Task[Any]] = set()
        self._cancel_owed: set[asyncio.Task[Any]] = set()
        # The task that entered `async with session:` (run_async()'s, too);
        # None outside. Its boxes count as nobody's once it waits for input:
        # an idle Ctrl+C ends them, as does the exit.
        self._app_task: asyncio.Task[Any] | None = None
        # The task running the Application while `async with session:` (or
        # run_async()) runs it; None outside.
        self._app_run: asyncio.Task[Any] | None = None
        # Set to True by the Ctrl+C binding when it cancels the foreground
        # query: the "Operation cancelled..." line for the boxes that cancel
        # ends waits until the query is done (see _announce_cancel), and
        # _run_query clears it.
        self._user_cancelled_handler: bool = False
        # Boxes were cancelled during a Ctrl+C of the handler: one
        # "Operation cancelled..." follows them once the handler ends.
        self._cancel_line_pending: bool = False

        # Dialog manager (lazy initialization)
        self._dialog_manager: DialogManager | None = None
        # Shown in the layout's inline-dialog slot while no inline dialog is open.
        self._no_inline_dialog = Window(height=0)
        # Blank rows as tall as an open box dialog: see _inline_dialog_content.
        # Its control reports a menu position at its top-left: the box floats
        # from there (a window not in focus records no cursor position).
        self._room_control = _RoomControl()
        self._box_dialog_room = Window(self._room_control, height=self._box_dialog_rows)

        # Create components
        self._default_buffer = self._create_default_buffer()
        self.app = self._create_application()
        # Decides whether the key being read is dropped (the eager binding
        # in _create_key_bindings): from the scope on top of the screen.
        self._prompt = PromptScope()
        self._gate = KeyGate(self.app, self._on_top)
        self.app.key_processor.after_key_press += self._key_read
        if _is_rich_renderable(status_text):
            # Drawn as ANSI, as the status_text setter draws one.
            self._status_text = self._display.to_ansi(status_text)

    def _get_prompt_string(self) -> str:
        """Get the prompt's visible text (any AnyFormattedText form, e.g.
        HTML or ANSI objects, callables, fragment lists)."""
        return fragment_list_to_text(to_formatted_text(self._text_of(self._message, "message")))

    def _input_wanted(self) -> bool:
        """True when submitted input would reach someone: a task is waiting
        in prompt_async() (the input loop, or a query asking a follow-up).

        False while a query runs without asking, and in the gap between one
        line resolving the pending future and the loop's next
        prompt_async(): a second line arriving in the same read (typed
        ahead during a blocking handler, say) lands there.
        """
        pending = self._pending_input
        return pending is not None and not pending.done()

    def _query_running(self) -> bool:
        """True while a foreground query runs (its cleanup too)."""
        foreground = self._foreground
        return foreground is not None and not foreground.done()

    def _check_loop(self, call: str) -> None:
        """Refuse a call awaited on another event loop than the session's
        (a thread's own): the session's input and keys run on its loop, so
        it would never be woken."""
        run = self._app_run
        if run is not None and asyncio.get_running_loop() is not run.get_loop():
            raise RuntimeError(
                f"{call} runs on the session's event loop, not on another "
                f"thread's: from a thread, hand it to the session's loop with "
                f"asyncio.run_coroutine_threadsafe(coro, loop), loop being the "
                f"one `async with session:` runs on"
            )

    def _cancel_query(self, *, by_user: bool = False) -> None:
        """Cancel the running foreground query; the one place that does.

        The session cancels a query once: the app stopping, or the caller
        of query() being cancelled, leaves a query that's already unwinding
        alone, so its finally blocks run to the end (closing a stream, a
        connection, a subprocess). Each Ctrl+C (``by_user``) cancels again:
        the way out of a cleanup that hangs.
        """
        if not self._query_running():
            return
        if by_user:
            # Mark before cancel: the "Operation cancelled..." line waits
            # until the query is done (see _announce_cancel).
            self._user_cancelled_handler = True
        elif self._query_cancelled:
            return
        self._query_cancelled = True
        assert self._foreground is not None
        self._foreground.cancel()

    def _record_input(self, text: str) -> None:
        """A line becomes input: it goes into the input history (↑) and
        is echoed."""
        if text.strip():
            try:
                self._input_history.append_string(text)
            except Exception as exc:
                # The backend is the app's (a FileHistory whose directory
                # went, a full disk): the line still runs.
                self._history_failed(exc)
            if self._echo_input:
                self._display.user_input(self._get_prompt_string(), text)

    def _on_top(self) -> Scope | None:
        """The scope on top of the screen, which the keys go to: the open
        dialog's opening, else the prompt."""
        manager = self._dialog_manager
        if manager is not None and manager._opening is not None:
            return manager._opening
        return self._prompt

    def _history_failed(self, exc: Exception) -> None:
        """Storing a line in the input history raised: logged each time,
        said once (↑ still recalls the session's lines)."""
        logger.error("The input history couldn't save a line", exc_info=exc)
        if not self._history_warned:
            self._history_warned = True
            detail = format_exception_detail(exc)
            self._display.warning(f"The input history couldn't save a line: {detail}")

    def _key_read(self, _processor: object) -> None:
        """A key processed. The app's first read of its input brings the
        keys the terminal held from before it started, all at once:
        typeahead, if there were any, ends once they're processed."""
        if self._typeahead and not self._typeahead_ending:
            self._typeahead_ending = True
            asyncio.get_running_loop().call_soon(self._end_typeahead)

    def _end_typeahead(self) -> None:
        self._typeahead = False

    def _busy_enter(self) -> None:
        """Enter while nobody waits for input: queue the line, or refuse it
        (it stays in the prompt, and the status bar says so). A line typed
        before the app was up is typeahead: kept for prompt_async()
        whatever input_while_busy says."""
        if self._input_while_busy == "queue" or self._typeahead:
            text = self._default_buffer.text
            if text.strip():
                self._queued.append(text)
                self._default_buffer.reset()
                self._invalidate()
            return
        self._show_busy()

    def _show_busy(self) -> None:
        """Say the session is busy: nobody waits for input. Ctrl+C is
        offered only when it has a query to cancel (a loop doing its work
        outside query() has none)."""
        if self._query_running():
            self._show_hint(self._BUSY_STATUS)
        else:
            self._show_hint(self._BUSY_NO_QUERY_STATUS)

    def _show_hint(self, hint: str) -> None:
        """Draw a status hint in place of the status."""
        self._hint = hint
        self._invalidate()

    def _clear_hint(self) -> None:
        """Draw the status again (a status the app set meanwhile, such as
        the handler reporting its result, has cleared the hint already)."""
        if self._hint is None:
            return
        self._hint = None
        self._invalidate()

    def _status_now(self) -> AnyFormattedText:
        """The status to draw: the hint, while one shows. The background
        hint lasts only while a box is open."""
        if self._hint == self._BACKGROUND_STATUS and not self._manager.has_active_boxes:
            self._hint = None
        return self._status_text if self._hint is None else self._hint

    def _create_default_buffer(self) -> Buffer:
        """Create the main input buffer."""

        def accept_handler(buff: Buffer) -> bool:
            """Handle input acceptance."""
            # Backstop for the check in the Enter binding (accept_input),
            # which refuses before prompt_toolkit touches the buffer. Note
            # the return value means *keep_text*: True keeps the draft.
            if not self._input_wanted():
                self._busy_enter()
                return True
            # Input is accepted: a status hint no longer applies.
            self._clear_hint()

            text = buff.document.text

            self._record_input(text)

            # Signal that input is ready - handler decides whether to use thinking mode
            assert self._pending_input is not None  # checked by _input_wanted()
            self._pending_input.set_result(text)

            # Clear buffer for next input. Resetting here (rather than
            # returning False) empties it before validate_and_handle's own
            # append_to_history, which would otherwise record it twice.
            buff.reset()
            return True

        return Buffer(
            name=DEFAULT_BUFFER,
            history=self._input_history,
            completer=self._completer,
            complete_while_typing=self._complete_while_typing,
            accept_handler=accept_handler,
            multiline=False,
        )

    def _create_session_layout(self) -> Any:
        """Create the layout using the layout module."""
        return create_layout(
            default_buffer=self._default_buffer,
            message=lambda: self._polled(self._message, "message"),
            thinking_max_lines=self._thinking_max_lines,
            get_status_text=lambda: self._polled(self._status_now(), "status_text"),
            is_status_bar_enabled=lambda: self._enable_status_bar,
            thinking_manager=self._manager,
            completions_menu_height=self._completions_menu_height,
            inline_dialog=DynamicContainer(self._inline_dialog_content),
            queued=self._queued_rows(),
        )

    def _queued_rows(self) -> AnyContainer:
        """The queued lines under the input area, one row each. Past
        _MAX_QUEUED_ROWS, the oldest show (they run next) and the last row
        counts the rest."""
        def rows() -> list[str]:
            queued = list(self._queued)
            if len(queued) <= self._MAX_QUEUED_ROWS:
                return [f"  queued: {line}" for line in queued]
            shown = self._MAX_QUEUED_ROWS - 1
            return [f"  queued: {line}" for line in queued[:shown]] + [
                f"  … {len(queued) - shown} more queued"
            ]

        def text() -> FormattedText:
            return FormattedText([("class:queued-input", "\n".join(rows()))])

        def height() -> Dimension:
            # None of the rows is required: in a short terminal the prompt
            # and the status bar keep theirs.
            count = min(len(self._queued), self._MAX_QUEUED_ROWS)
            return Dimension(min=0, preferred=count, max=count)

        return ConditionalContainer(
            Window(
                FormattedTextControl(text),
                height=height,
                wrap_lines=False,
            ),
            # Left out of the app's last frame: lines still queued at exit
            # are dropped, so the scrollback shouldn't keep them.
            filter=Condition(lambda: bool(self._queued)) & ~is_done,
        )

    def _polled(self, text: AnyFormattedText, name: str) -> AnyFormattedText:
        """Text about to be drawn, the session's ``name`` ("message",
        "status_text"). A callable is re-read every POLL_INTERVAL while
        it's drawn: nothing says when its text changes."""
        if callable(text):
            self._frames.redraw_in(POLL_INTERVAL)
        return self._text_of(text, name)

    def _text_of(self, text: AnyFormattedText, name: str) -> AnyFormattedText:
        """``text``, or a callable's result if it's text: "" when it isn't,
        or when the callable raises (logged once per callable and
        ``name``), since either raised at every redraw."""
        if isinstance(text, tuple):
            # Pairs, checked when set: prompt_toolkit draws only a list.
            return FormattedText(text)
        if not callable(text):
            return text
        try:
            return drawn_text(text(), f"a callable {name} must return")
        except Exception:
            if self._failed_texts.get(name) is not text:
                self._failed_texts[name] = text
                logger.exception("The callable %s failed; it's drawn as empty", name)
            return ""

    def _create_application(self) -> Application:
        """Create the Application object."""

        # Key bindings
        kb = self._create_key_bindings()

        app: Application = Application(
            layout=self._create_session_layout(),
            style=DynamicStyle(lambda: self._style),
            key_bindings=kb,
            # No refresh_interval: redrawn when something changes or an
            # animation asks (FrameScheduler), so an idle prompt costs
            # nothing. Bursts of writes are capped at 30 redraws a second.
            min_redraw_interval=1 / 30,
            color_depth=self._effective_color_depth,
        )
        # The open dialog's draw handler, first after each draw: added
        # once, before any of the app's. Added per show, after the app's,
        # it was skipped for a draw in which an app's handler removed
        # itself (prompt_toolkit's Event then skips the next handler), and
        # the dialog wasn't counted as drawn.
        app.after_render += self._dialog_drawn
        # Every resize redraws: each draw tells _resizes the terminal's size.
        app.before_render += lambda sender: self._resizes.seen(sender.output.get_size())
        # A frame reads each box's text once (ThinkingBoxControl.hold_text).
        app.before_render += lambda sender: self._manager.hold_texts(True)
        app.after_render += lambda sender: self._manager.hold_texts(False)
        return app

    def _create_key_bindings(self) -> KeyBindings:
        """Create key bindings for the session."""
        kb = KeyBindings()

        # Ctrl+C stops, and never exits (Ctrl+D does): the running query,
        # else what's left at an idle prompt. The lines queued behind a query
        # go either way: stopped, nothing starts next. While the session
        # prints (run_in_terminal), the terminal is in cooked mode, and
        # Ctrl+C arrives as SIGINT: prompt_toolkit's <sigint> key. While a
        # dialog is open, Ctrl+C is the dialog's: its binding, after this
        # one, closes it (DialogManager), and the query goes on.
        @kb.add("c-c")
        @kb.add("<sigint>")
        def cancel(event: KeyPressEvent) -> None:
            """Stop the running query, or clear an idle prompt."""
            at_prompt = event.app.layout.has_focus(self._default_buffer)
            if not self._query_running() and not self._input_wanted():
                # Busy outside a query (a loop doing its work itself, in
                # the app's own task): nothing to stop, so the queued lines
                # still run next, and that task's boxes are its live work.
                if at_prompt:
                    self._show_busy()
                return
            dropped = bool(self._queued)
            # A Ctrl+D typed before the app was up goes with the typed lines.
            self._typed_eof = False
            if dropped:
                self._queued.clear()
                self._invalidate()
            if self._query_running():
                # Its boxes are finished as it unwinds (and by _run_query's
                # cleanup); a background task's live box keeps going. The
                # typed draft stays: one thing stops at a time.
                self._cancel_query(by_user=True)
                return
            # An idle prompt. The waiting prompt_async() is left alone: it
            # still delivers the next line. The draft is cleared where the
            # prompt has the focus.
            cleared = at_prompt and bool(self._default_buffer.text)
            if cleared:
                self._default_buffer.reset()
            # End the boxes nobody else will end (their task ended, no known
            # owner, or the app's own task opened them). A live task's box is
            # that task's to end.
            ended = self._manager.finish_owned_by(self._app_task)
            self._announce_cancel(bool(ended))
            if self._manager.has_active_boxes:
                # Only live tasks' boxes are left: their work is theirs to
                # stop; say how to leave.
                self._show_hint(self._BACKGROUND_STATUS)
            elif at_prompt and not (dropped or cleared or ended):
                # Where Ctrl+D would exit (the prompt has the focus).
                self._show_hint(self._IDLE_STATUS)

        # Exit (EOF) — only on an empty input line, matching readline
        # semantics. With text in the buffer this binding is inactive and
        # prompt_toolkit's default emacs binding (delete-char) handles the
        # key, so a typed draft is never destroyed by a stray Ctrl+D. The
        # prompt must also have focus: in a dialog's text field Ctrl+D is
        # delete-char, whatever the (hidden) main buffer holds.
        @kb.add(
            "c-d",
            filter=has_focus(DEFAULT_BUFFER)
            & Condition(lambda: not self._default_buffer.text),
        )
        def exit_app(event: KeyPressEvent) -> None:
            """Exit the application: at an idle prompt, where someone waits
            for input and no query runs."""
            if self._typeahead and not self._input_wanted():
                # Typed before the app was up: the loop gets EOFError once
                # it has read the lines typed before it.
                self._typed_eof = True
                return
            if self._query_running() or not self._input_wanted():
                # Exiting doesn't stop work on the way out: Ctrl+C stops a
                # query. The status bar says the session is busy while the
                # prompt isn't taking input; at a query's follow-up there's
                # nothing to say.
                if not self._input_wanted():
                    self._show_busy()
                return
            # The waiting prompt_async() gets the documented EOFError at once.
            assert self._pending_input is not None  # checked by _input_wanted()
            self._pending_input.set_exception(EOFError())
            event.app.exit()

        # Enter to submit (when not thinking)
        @kb.add("enter", filter=has_focus(DEFAULT_BUFFER))
        def accept_input(event: KeyPressEvent) -> None:
            """Accept input, or refuse it when nobody is waiting for it."""
            if not self._prompt.is_available:
                return  # held after a dialog: no hint, the draft stays
            # Refused input stays in the buffer, untouched: if we accepted,
            # the text would be echoed and the buffer cleared, but nobody
            # would pick it up — it would just vanish. The check runs here,
            # before validate_and_handle(), so prompt_toolkit neither
            # clears the draft nor records it in the input history.
            if not self._input_wanted():
                self._busy_enter()
                return
            self._default_buffer.validate_and_handle()

        @kb.add(
            "up",
            filter=has_focus(DEFAULT_BUFFER)
            & Condition(lambda: bool(self._queued) and not self._default_buffer.text),
        )
        def recall_queued(event: KeyPressEvent) -> None:
            """Up on an empty prompt: the newest queued line, back to edit."""
            text = self._queued.pop()
            self._default_buffer.document = Document(text, len(text))
            self._invalidate()

        # The key gate (KeyGate.drops): a dialog that isn't settled drops
        # the keys that reach it. Among the app's own bindings, so it's
        # found before a dialog's first draw too, when its windows aren't
        # linked to their parents yet; eager, so it outranks every
        # non-eager binding of the keys it drops. Each show puts it last
        # within app.key_bindings, so it outranks the app's other Keys.Any
        # bindings too; an eager binding on a named key, or a focused
        # widget's eager Keys.Any binding, still outranks it. The filter
        # reads the gate when asked: the gate is made with the app, after
        # these bindings.
        @kb.add(Keys.Any, filter=Condition(lambda: self._gate.drops()), eager=True)
        def gate(event: KeyPressEvent) -> None:
            """A key the gate drops: nothing happens."""

        self._gate_handler = gate

        # Expand/collapse — toggle all via manager
        @kb.add(self._expand_key, filter=Condition(self._manager.can_toggle))
        def toggle_expand(event: KeyPressEvent) -> None:
            self._manager.toggle_all()
            self._invalidate()

        return kb

    def _theme_style(self, styles: ThinkingPromptStyles) -> BaseStyle:
        """``styles`` as a prompt_toolkit style. At 1 bit (NO_COLOR, a
        1-bit theme), where colors show nothing, with reverse video on the
        selections, the focused button and a scrollbar's thumb: made of
        colors alone, they'd vanish (a dropdown's rows have no ❯)."""
        style = styles.to_style()
        if self._no_color or styles.color_depth is ColorDepth.DEPTH_1_BIT:
            return merge_styles([style, _ONE_BIT_SELECTIONS])
        return style

    def _effective_color_depth(self) -> ColorDepth | None:
        """NO_COLOR (env, at construction) wins; else the theme's hint."""
        if self._no_color:
            return ColorDepth.DEPTH_1_BIT
        return self._theme_depth

    @property
    def styles(self) -> ThinkingPromptStyles:
        """The theme in use: the instance passed as ``theme=`` (not a copy),
        or a built-in one. A field changed on it shows once it's passed to
        set_theme() again; dataclasses.replace() makes a tweaked copy."""
        return self._styles

    def set_theme(
        self, theme: str | ThinkingPromptStyles, *, repaint: bool = False
    ) -> None:
        """Switch the active theme at runtime.

        The live UI (prompt, thinking boxes, dialogs) re-renders in the
        new theme on the next paint. Content already printed to the
        terminal (scrollback) keeps its original colors — only the
        Display's ``get_style`` callable and the Application's
        ``DynamicStyle`` are re-read; scrollback lines already written to
        the terminal are not retroactively recolored, unless
        ``repaint=True`` is passed.

        Args:
            theme: Theme name ('terminal', 'dark', 'light', 'mono') or a
                ThinkingPromptStyles instance.
            repaint: If True, clear the screen and scrollback and re-print
                the transcript in the new theme. Markdown and code re-render
                from source; rich/raw ANSI keeps its original colors.
                Terminals that do not support scrollback erase (CSI 3J)
                keep old content above the viewport; the visible screen
                still repaints fully.

        Raises:
            TypeError: If theme is neither a str nor a ThinkingPromptStyles.
            ValueError: For unknown theme names, repaint that isn't True or
                False, or a field that isn't a style the session can use
                (named; see ThinkingPromptStyles). The session keeps the
                theme it had.
        """
        check_flag("repaint", repaint)
        resolved = resolve_theme(theme)
        # Built before anything is switched, so a theme that can't be built
        # leaves styles, the style and the Display as they were.
        style = self._theme_style(resolved)
        self._display.set_theme(resolved)
        self._styles = resolved
        self._theme_depth = resolved.color_depth
        self._style = style
        if repaint:
            self._repaint_console()
        self._invalidate()

    def _repaint_console(self) -> None:
        """Clear screen + scrollback and print the transcript, as it is now,
        again. While the app runs that's one run_in_terminal job (the UI
        erased and redrawn once), queued in order with the prints
        print_formatted_text queues: one already queued prints before the
        clear, a later one after the transcript, and two repaints in a row
        print it once."""
        contents = self._display.printed_contents()

        def repaint(output: Output) -> None:
            output.erase_screen()
            output.cursor_goto(0, 0)
            # Scrollback erase isn't part of Output's interface: CSI 3J.
            output.write_raw("\x1b[3J")
            self._display.print_now(output, contents)
            output.flush()

        self._in_terminal(repaint)

    def _in_terminal(self, job: Callable[[Output], None]) -> None:
        """Run ``job`` on the terminal's output. While the app runs, it's a
        run_in_terminal job (the UI erased, then redrawn after it), queued
        in order with the prints print_formatted_text queues: one already
        queued prints before it, a later one after it. Otherwise it runs
        now."""
        app = self.app
        if app and app.is_running and app.loop is not None:
            app.loop.call_soon_threadsafe(lambda: run_in_terminal(lambda: job(app.output)))
        else:
            job(get_app_session().output)

    def _repaint_after_resize(self) -> None:
        """Repaint once the terminal stopped changing size, which left rows
        of the live UI behind (see resize.py)."""
        if self.app and self.app.is_running:
            self._repaint_console()

    def _invalidate(self) -> None:
        """Trigger a UI refresh."""
        if self.app and self.app.is_running:
            self.app.invalidate()

    # =========================================================================
    # Welcome Message
    # =========================================================================

    def _print_welcome(self) -> None:
        """Print the welcome message before starting the app."""
        if self._app_info is None:
            return

        content = self._app_info.get_welcome_content()
        try:
            self._display.welcome(content)
        except ValueError:
            logger.exception("The welcome_message callable's result isn't text; nothing is printed")

    # =========================================================================
    # Thinking API
    # =========================================================================

    def start_thinking(
        self,
        content_callback: ContentCallback | None = None,
        *,
        title: str | None = None,
        border: bool | None = None,
        order: int = 0,
        max_lines: int | None = None,
        content_format: ContentFormat = "plain",
        overflow: Overflow = "tail",
    ) -> ThinkingBox:
        """
        Start a thinking box and return it.

        Write to the box to show text in it. To show text you already hold,
        pass ``content_callback`` instead: the box re-reads it while it's
        drawn (every 0.1 s), and can be read but not written to. The
        callback must be thread-safe if the text changes in another thread.

        Args:
            content_callback: Returns the text to show. If None, the box
                holds its own text, which you write.
            title: Title on the box's header line (default: the session's
                ``thinking_title``).
            border: False: the header line is just the spinner and the
                title, with no line (default: the session's
                ``thinking_border``).
            order: Sort key for multiple boxes (higher = closer to prompt).
            max_lines: Max collapsed lines (overrides session default). 0:
                the title line only, a processing indicator: its text
                shows expanded (Ctrl+T) and isn't echoed.
            content_format: Format for rendering ("plain" or "ansi").
            overflow: Which end of content that overflows the box stays
                visible — in the box and in the echo when it finishes:
                "tail" (newest lines, default) or "head" (first lines,
                e.g. for a task list).

        Returns:
            The ThinkingBox: write to it, retitle it, and finish it. It
            belongs to the calling task: a box that task leaves open is
            ended by the session (see the README's "When a Box Ends").

        Raises:
            TypeError: If content_callback isn't a callable or None.
            ValueError: If title isn't a str or None, max_lines an int of
                at least 0 (or None), order an int, border True, False or
                None, content_format 'plain' or 'ansi', or overflow 'tail'
                or 'head'.

        Example:
            box = session.start_thinking(title="Processing")
            box.append("Processing...\\n")
            await asyncio.sleep(0.5)
            box.set_title("Finishing")
            box.append("Done!\\n")
            box.finish()
        """
        if content_callback is not None and not callable(content_callback):
            raise TypeError(f"content_callback must be a callable or None, got {content_callback!r}")
        check_text("title", title, optional=True)
        check_flag("border", border, optional=True)
        # 0: the title line only; 1: the newest row, no hint.
        check_count("max_lines", max_lines, 0, optional=True)
        # Any int sorts; anything else would fail the next redraw's sort.
        if not isinstance(order, int) or isinstance(order, bool):
            raise ValueError(f"order must be an int, got {order!r}")
        check_choice("content_format", content_format, ("plain", "ansi"))
        check_choice("overflow", overflow, ("tail", "head"))
        box = self._manager.create_box(
            content_callback,
            title=title if title is not None else self._thinking_title,
            border=border,
            order=order,
            max_lines=max_lines,
            content_format=content_format,
            overflow=overflow,
        )
        owner = box._owner
        if owner is not None and owner not in self._box_owners:
            # Watched until it ends: the boxes it left open end then.
            self._box_owners.add(owner)
            owner.add_done_callback(self._box_owner_ended)
        return box

    def _box_owner_ended(self, task: asyncio.Task[Any]) -> None:
        """A task that opened boxes has ended: the boxes it left open end
        now, echoed as finish() would, and after a cancelled task's, one
        "Operation cancelled..." (as a cancelled thinking() block says).
        The foreground query's are left to its cleanup (_run_query), which
        ends them the same way."""
        self._box_owners.discard(task)
        if task is self._foreground:
            return
        ended = self._manager.finish_opened_by(task)
        owed = task in self._cancel_owed
        self._cancel_owed.discard(task)
        # A cancel the task caught (a time limit on an inner block, say)
        # cancelled nothing: the task went on.
        if task.cancelled():
            self._announce_task_cancel(task, bool(ended) or owed)

    def _in_query(self, task: asyncio.Task[Any] | None) -> bool:
        """True for the foreground query's task, and the tasks it started or
        those started (they inherit its context), until the query's cleanup
        (a sub-task's done callbacks can run after the query has ended,
        before its cleanup). Read in the task's context: in it, or in a
        done callback it added."""
        mark = self._query_mark
        return mark is not None and task is not None and _QUERY_MARK.get() is mark

    def _announce_task_cancel(self, task: asyncio.Task[Any] | None, ended: bool) -> None:
        """Say "Operation cancelled..." after the boxes a cancel of ``task``
        ended. In the running query, its own task or one it started, the
        line waits for the query: a time limit the query catches cancels a
        block (in its own task with asyncio.timeout(), and with wait_for()
        on 3.12+; in a task of its own with wait_for() before 3.12, and
        gather()), not the query. The query's cleanup says it, once, if the
        query ends cancelled."""
        if ended and self._in_query(task):
            self._query_cancel_owed = True
            return
        self._announce_cancel(ended)

    def _announce_cancel(self, ended: bool) -> None:
        """Say "Operation cancelled..." after the boxes a cancel ended.

        While Ctrl+C is cancelling the query, the line waits until the
        query is done, so one line follows every box that cancel ends
        (see _run_query). When nothing ended, there's nothing to say.
        """
        if not ended:
            return
        if self._user_cancelled_handler:
            self._cancel_line_pending = True
        else:
            self._display.system("Operation cancelled...")
            self._invalidate()

    @property
    def is_thinking(self) -> bool:
        """True while any thinking box is open, a background task's too (so
        it can be True at an idle prompt)."""
        return self._manager.has_active_boxes

    @property
    def has_queued_input(self) -> bool:
        """True while a line typed while busy (input_while_busy="queue"),
        or typed before the app was up (typeahead, in either mode), waits:
        prompt_async() returns it next, without waiting. A loop takes them
        all with ``while session.has_queued_input: ... await
        session.prompt_async()``."""
        return bool(self._queued)

    @asynccontextmanager
    async def thinking(
        self,
        *,
        title: str | None = None,
        border: bool | None = None,
        content_format: ContentFormat = "plain",
        echo: bool | None = None,
        order: int = 0,
        max_lines: int | None = None,
        overflow: Overflow = "tail",
    ) -> AsyncIterator[ThinkingBox]:
        """
        Context manager for thinking operations: yields a ThinkingBox and
        finishes it when the block ends.

        Args:
            title: Optional title for the thinking separator.
            border: False: the header line is just the spinner and the
                title (default: the session's ``thinking_border``).
            content_format: Format for rendering ("plain" or "ansi").
            echo: If True, print the box's text to the console
                (and keep it for repaints) when the block ends; if False,
                drop it. None (default) follows the session's
                thinking_echo.
            order: Sort key for multiple boxes (higher = closer to prompt).
            max_lines: Max collapsed lines (overrides session default); 0:
                the title line only.
            overflow: Which end of overflowing content stays visible, in
                the box and the finish echo: "tail" (newest lines, default)
                or "head" (first lines).

        Yields:
            ThinkingBox: the box, to write to and retitle.

        Raises:
            ValueError: As start_thinking() raises it, or if echo isn't
                True, False or None (before the block runs).

        Example:
            async with session.thinking(title="Processing") as box:
                box.append("Working...\\n")
                await asyncio.sleep(1)
                box.set_title("Finishing")
                box.append("Done!\\n")

            # Thinking is automatically finished when exiting the context

        Example with Rich-styled lines:
            async with session.thinking() as box:
                box.append_rich("[dim]  Step 1: Load data[/dim]\\n")
                box.append_rich("[dim]  Step 2: Process[/dim]\\n")

                await do_step_1()
                box.set_line_rich(0, "[green]✓ Step 1: Load data[/green]")
                box.set_line_rich(1, "[bold]⟳ Step 2: Processing...[/bold]")

                await do_step_2()
                box.set_line_rich(1, "[green]✓ Step 2: Process[/green]")

        Note:
            The box's content is kept however the block ends. If the block
            is cancelled (e.g. Ctrl+C), "Operation cancelled..." follows the
            content; if it raises, the exception propagates after the box
            is finished.
        """
        check_flag("echo", echo, optional=True)
        box = self.start_thinking(
            title=title,
            border=border,
            content_format=content_format,
            order=order,
            max_lines=max_lines,
            overflow=overflow,
        )
        try:
            yield box
        except asyncio.CancelledError:
            ended = self._manager.finish(box, echo=echo)
            task = asyncio.current_task()
            if task is not None and self._manager.has_boxes_opened_by(task):
                # Its other boxes end with it: one line after them all,
                # if the cancel ends the task (it may catch it and go on).
                if ended:
                    self._cancel_owed.add(task)
            elif task is not None and task in self._cancel_owed:
                # Its last box: the line owed for its inner blocks is this one.
                self._cancel_owed.discard(task)
                self._announce_task_cancel(task, True)
            else:
                self._announce_task_cancel(task, ended)
            raise
        except BaseException:
            box.finish(echo=echo)
            self._cancel_caught()
            raise
        else:
            box.finish(echo=echo)
            self._cancel_caught()

    def _cancel_caught(self) -> None:
        """A thinking() block ended without a cancel. If it was its task's
        last box, a cancel that ended inner blocks of its was caught: the
        line they owed is dropped."""
        task = asyncio.current_task()
        if task is not None and not self._manager.has_boxes_opened_by(task):
            self._cancel_owed.discard(task)

    # =========================================================================
    # Output API
    # =========================================================================

    def add_response(
        self,
        content: str | Sequence[OneStyleAndTextTuple] | HTML | ANSI,
        *,
        markdown: bool = False,
    ) -> None:
        """
        Add a response to the console and transcript.

        This is the primary method for displaying assistant responses. Supports
        plain text, markdown, or prompt_toolkit's formatted text.

        Args:
            content: The response: a str, or formatted text ((style, text)
                pairs, such as a FormattedText, or HTML or ANSI).
            markdown: If True, render the str as markdown via Rich. Falls
                back to plain text if Rich is not installed. A link prints
                as its text and then its URL, ``the docs (https://…)``; a
                table's links are listed under it, a line each.

        Raises:
            ValueError: If content is neither a str nor formatted text (a
                pair whose style prompt_toolkit can't use included),
                markdown isn't True or False, or markdown=True comes with
                formatted text. Nothing is printed
                or kept then.

        Examples:
            # Plain text
            session.add_response("Hello, world!")

            # Markdown (rendered via Rich)
            session.add_response("# Title\\n- Item 1\\n- Item 2", markdown=True)

            # Pre-formatted text with styles
            formatted = FormattedText([("bold", "Title: "), ("", "Content")])
            session.add_response(formatted)
        """
        check_flag("markdown", markdown)
        if not isinstance(content, str):
            if markdown:
                raise ValueError(f"add_response(markdown=True) takes a str, got {content!r}")
            # As a FormattedText: prompt_toolkit's print shows a plain list
            # as its repr.
            self._display.formatted(checked_fragments(content, "add_response() takes"))
            return

        # Handle markdown
        if markdown:
            self._display.markdown(content)
            return

        # Plain text
        self._display.response(content)

    def add_system(self, content: str | Sequence[OneStyleAndTextTuple] | HTML | ANSI) -> None:
        """
        Print a system message: a note from the app rather than an answer
        (e.g. "Connecting..."), in the system style.

        Args:
            content: The message: a str, or formatted text ((style, text)
                pairs, such as a FormattedText, or HTML or ANSI), shown in
                its own style over the system style.

        Raises:
            ValueError: If content is neither a str nor formatted text.
                Nothing is printed or kept then.

        Example:
            session.add_system("Connecting to server...")
        """
        self._display.system(_note(content, "add_system() takes"))

    def add_error(self, content: str | Sequence[OneStyleAndTextTuple] | HTML | ANSI) -> None:
        """
        Add an error message with [ERROR] prefix.

        Args:
            content: The message: a str, or formatted text ((style, text)
                pairs, such as a FormattedText, or HTML or ANSI), shown in
                its own style over the error style.

        Raises:
            ValueError: If content is neither a str nor formatted text.
                Nothing is printed or kept then.

        Example:
            session.add_error("Failed to connect to server")
            # Displays: [ERROR] Failed to connect to server
        """
        self._display.error(_note(content, "add_error() takes"))

    def add_warning(self, content: str | Sequence[OneStyleAndTextTuple] | HTML | ANSI) -> None:
        """
        Add a warning message with [WARN] prefix.

        Args:
            content: The message: a str, or formatted text ((style, text)
                pairs, such as a FormattedText, or HTML or ANSI), shown in
                its own style over the warning style.

        Raises:
            ValueError: If content is neither a str nor formatted text.
                Nothing is printed or kept then.

        Example:
            session.add_warning("Rate limit approaching")
            # Displays: [WARN] Rate limit approaching
        """
        self._display.warning(_note(content, "add_warning() takes"))

    def add_success(self, content: str | Sequence[OneStyleAndTextTuple] | HTML | ANSI) -> None:
        """
        Add a success message with [OK] prefix.

        Args:
            content: The message: a str, or formatted text ((style, text)
                pairs, such as a FormattedText, or HTML or ANSI), shown in
                its own style over the success style.

        Raises:
            ValueError: If content is neither a str nor formatted text.
                Nothing is printed or kept then.

        Example:
            session.add_success("Operation completed")
            # Displays: [OK] Operation completed
        """
        self._display.success(_note(content, "add_success() takes"))

    def add_code(self, code: str, language: str = "python") -> None:
        """
        Add syntax-highlighted code.

        Uses Pygments for highlighting. Falls back to plain text if not installed.

        Args:
            code: The source code to highlight.
            language: The programming language (default: "python").

        Raises:
            ValueError: If ``code`` or ``language`` isn't a str (decode
                bytes first). Nothing is printed or kept then.

        Example:
            session.add_code("def hello():\\n    return 'world'", "python")
        """
        check_text("code", code)
        check_text("language", language)
        self._display.code(code, language)

    def add_rich(self, renderable: Any) -> None:
        """
        Add a Rich renderable (Panel, Table, Text, etc.) to the console and transcript.

        Converts the renderable to ANSI-formatted output using Rich's Console.
        Falls back to str() if Rich is not installed.

        Args:
            renderable: Any Rich renderable object (Panel, Table, Text, Tree, etc.).

        Example:
            from rich.panel import Panel
            from rich.table import Table

            # Display a panel
            session.add_rich(Panel("Hello World", title="Greeting"))

            # Display a table
            table = Table(title="Users")
            table.add_column("Name")
            table.add_column("Role")
            table.add_row("Alice", "Admin")
            table.add_row("Bob", "User")
            session.add_rich(table)
        """
        self._display.rich(renderable)

    def clear(self) -> None:
        """
        Clear the display and reset to startup state.

        Clears the terminal screen and transcript, and re-prints the
        welcome message. While the app runs, the screen clears in order
        with output already on its way: what was printed before clear()
        is cleared, what's printed after it stays.
        """
        def clear_screen(output: Output) -> None:
            output.erase_screen()
            output.cursor_goto(0, 0)
            output.flush()

        self._in_terminal(clear_screen)
        # The transcript goes now: what was added before this call is
        # what the screen clear removes.
        self._display.clear()

        # Re-print welcome message
        self._print_welcome()

        # Refresh UI
        self._invalidate()

    # =========================================================================
    # Exiting
    # =========================================================================

    def exit(self) -> None:
        """
        Exit the session: stop the app.

        Called by the running query (a run_async() handler, or what query()
        runs), it lets the query finish: the code after exit() runs, and the
        app stops when the query ends (Ctrl+C still cancels it). Meanwhile
        prompt_async() raises EOFError: no more input is read. Called from
        anywhere else (another task, a dialog's button, a key binding), it
        stops the app now, cancelling a running query.

        From a thread (one the running query waits on too) it's handed to
        the session's event loop, and stops the app there at once. Open boxes are handled as on any exit (see
        run_async()). Calling it again from the query, or once the app is
        stopping or has stopped, does nothing.

        Example:
            @session.on_input
            async def handle(text: str):
                if text.strip() == "/quit":
                    session.exit()
                    session.add_system("Goodbye")
                    return
                # ... handle other input
        """
        if not self.app.is_running:
            return
        run = self._app_run
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # no event loop in this thread
            running = None
        if run is not None and running is not run.get_loop():
            # From a thread: the app stops on its own loop.
            run.get_loop().call_soon_threadsafe(self.exit)
            return
        caller = asyncio.current_task() if running is not None else None
        if caller is not None and caller is self._foreground:
            self._exit_after_query = True
            # No more input: a task already waiting for some is told so.
            pending = self._pending_input
            if pending is not None and not pending.done():
                pending.set_exception(EOFError())
        else:
            self._exit_app()

    # =========================================================================
    # Handler Registration
    # =========================================================================

    def on_input(self, func: _HandlerT) -> _HandlerT:
        """
        Decorator to register an input handler.

        The handler is called when the user submits input. It receives the
        input text as a string and can be sync or async. The handler decides
        whether to use thinking mode by calling start_thinking().

        Warning:
            Handlers run on the event loop. A synchronous handler blocks
            the UI for its entire duration — the screen freezes, spinners
            stop, and Ctrl+C is not processed until it returns. Use an
            async handler for anything that takes time, and wrap blocking
            calls with ``await asyncio.to_thread(...)``.

        Example:
            session = ThinkingPromptSession()

            @session.on_input
            async def handle(text: str):
                if not text.strip():
                    return

                async with session.thinking() as box:
                    box.append("Processing...\\n")
                    await asyncio.sleep(1)

                session.add_response(f"Echo: {text}")

            await session.run_async()  # No handler arg needed

        Args:
            func: The handler function to register.

        Returns:
            The handler function (unchanged).

        Raises:
            TypeError: If func isn't callable.
        """
        if not callable(func):
            raise TypeError(f"on_input() takes a function, got {func!r}")
        self._input_handler = func
        return func

    # =========================================================================
    # Running the Application
    # =========================================================================

    async def __aenter__(self) -> ThinkingPromptSession:
        """Run the session until the block ends: print the welcome, then
        start the Application. Inputs are read with prompt_async(), and
        query() runs one input's work. Stdin closing stops the app at
        once, as exit() from outside the query does: a running query is
        cancelled, queued lines are dropped, prompt_async() raises
        EOFError, and the block ends normally.

        Raises:
            RuntimeError: If the session is already running.
        """
        if self._app_run is not None:
            raise RuntimeError("The session is already running")
        self._prompt.exit()
        self._prompt = PromptScope()  # each block starts with the prompt available
        self._print_welcome()
        self._app_task = asyncio.current_task()
        self._typeahead = self._typeahead_ending = self._typed_eof = False
        started = asyncio.Event()
        def pre_run() -> None:
            # Keys the terminal holds from before the app started reading
            # (typed while it imported and started) are typeahead.
            self._typeahead = _keys_waiting(self.app.input)
            started.set()

        # The app's task starts with no dialog's scopes, whoever enters
        # the block: a task a dialog's button started runs under that
        # show, and the app handles each key in a copy of this context.
        # Carried there, that show made the dialog's own Escape and
        # buttons, shown again, count as late work from it.
        run = context_without_scopes().run(
            asyncio.ensure_future, self.app.run_async(pre_run=pre_run))
        run.add_done_callback(self._app_stopped)
        self._app_run = run
        waiting = asyncio.ensure_future(started.wait())
        try:
            await asyncio.wait({waiting, run}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            run.cancel()
            await self._until_stopped(run, self._let_go_of_app)
            raise
        finally:
            waiting.cancel()
        if not started.is_set():
            # The app ended before it started (e.g. no terminal): its error.
            self._let_go_of_app()
            run.result()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Stop the app, then end the boxes as any exit does."""
        run = self._app_run
        if run is None:
            return
        try:
            if not (run.done() or self.app.is_done):
                # What the block printed last goes above the app's last
                # frame, as every print does: the prints queued run first.
                # Shielded: cancelled, prompt_toolkit's chain of terminal
                # jobs broke, and the app's exit waited for it forever.
                await asyncio.shield(run_in_terminal(lambda: None))
        finally:
            self._exit_app()
            await self._until_stopped(run, self._app_ended)
        error = None if run.cancelled() else run.exception()
        # Stdin closing stops the app with EOFError, which prompt_async()
        # has raised already.
        if error is not None and not isinstance(error, EOFError) and exc_info[1] is None:
            raise error

    async def _until_stopped(self, run: asyncio.Future[Any], ended: Callable[[], None]) -> None:
        """Wait for the app's run to end, then call ``ended`` (which lets go
        of it). Let go of sooner, a block entered again at once started the
        app while the old run still stopped, and its cleanup undid the new
        one. The wait goes on through a cancellation, raised once the run
        has ended: prompt_toolkit stops in a few loop turns, once its
        terminal jobs are done. Cancelled again, it stops waiting (the way
        out if the app never stops), and ``ended`` runs when the run ends."""
        cancelled: asyncio.CancelledError | None = None
        while not run.done():
            try:
                await asyncio.wait({run})
            except asyncio.CancelledError as exc:
                if cancelled is not None:
                    run.add_done_callback(lambda _run: ended())
                    raise
                cancelled = exc
        ended()
        if cancelled is not None:
            raise cancelled

    def _let_go_of_app(self) -> None:
        """The app's run has ended before the block was entered."""
        self._app_run = None
        self._app_task = None

    def _app_ended(self) -> None:
        """The app's run has ended as the block was left: the queued lines go,
        and the boxes nobody else will end end."""
        self._app_run = None
        self._queued.clear()
        # The next block starts at an empty prompt, as with no lines queued
        # (a draft the app sets before it stays).
        self._default_buffer.reset()
        # An exit() a query asked for that outlives the block is this
        # block's: it doesn't stop the next one.
        self._exit_after_query = False
        # The UI is gone. End the boxes nobody else will end, echoing
        # them below its last frame; a live task's box is left to it,
        # and ended when that task ends if the task doesn't end it
        # (_box_owner_ended).
        self._manager.finish_owned_by(self._app_task)
        self._app_task = None
        self._frames.cancel()
        self._resizes.cancel()

    def _app_stopped(self, run: asyncio.Future[Any]) -> None:
        """The app has stopped (Ctrl+D, exit(), the block ending): the
        foreground query is cancelled (once: see _cancel_query), and a
        waiting prompt_async() raises EOFError."""
        self._cancel_query()
        pending = self._pending_input
        if pending is not None and not pending.done():
            pending.set_exception(EOFError())

    async def prompt_async(self) -> str:
        """
        Wait for the next input line.

        Call it inside ``async with session:`` (a handler of run_async() is
        inside too, e.g. to ask a follow-up). The app runs for the whole
        block; this only waits for the next line it accepts. Lines queued
        while busy (input_while_busy="queue"), and lines typed before the
        app was up (typeahead, in either mode), come first, oldest first,
        each echoed as it's returned.

        Returns:
            The input line.

        Raises:
            EOFError: On Ctrl+D at an empty, idle prompt, and on any call
                once the app has stopped or been told to stop (Ctrl+D,
                exit(), also while the query that called exit() finishes,
                or stdin closing).
                Ctrl+C never exits: it stops the running query, or clears
                an idle prompt.
            RuntimeError: Outside ``async with session:``, or while another
                task is already waiting here: the next line is one task's.
                A task beside the input loop asks with a dialog. Also when
                awaited on another event loop than the session's (a
                thread's own): hand it over with
                asyncio.run_coroutine_threadsafe().
        """
        run = self._app_run
        if run is None:
            raise RuntimeError(
                "prompt_async() reads the input of a running session: "
                "call it inside `async with session:`"
            )
        self._check_loop("prompt_async()")
        if run.done() or self.app.is_done or self._exit_after_query:
            # Stopped, or told to stop (exit() takes the app a few loop
            # turns, or waits for the query that called it): queued lines
            # don't run after a quit.
            raise EOFError
        pending = self._pending_input
        if pending is not None and not pending.done():
            raise RuntimeError(
                "Another task is already waiting in prompt_async(): the next "
                "line is one task's. A task beside the input loop asks with a "
                "dialog (yes_no_dialog(), say)."
            )
        if self._queued:
            text = self._queued.popleft()
            self._clear_hint()
            self._record_input(text)
            # The prompt's copy of the history is from when the line was
            # queued: reset, it reloads it (Up recalls this line), keeping
            # the draft typed meanwhile and its cursor. A completion menu
            # open on the draft closes, and its undo goes: prompt_toolkit
            # reloads a buffer's history only as it resets it.
            self._default_buffer.reset(self._default_buffer.document)
            self._invalidate()
            return text
        if self._typed_eof:
            # A Ctrl+D typed before the app was up, after its lines: it
            # quits, as exit() does (a query asking this follow-up goes on
            # to its end). The typed lines' prints go first: the app's
            # last frame is drawn when it stops.
            self._typed_eof = False
            await asyncio.shield(run_in_terminal(lambda: None))  # see __aexit__
            self.exit()
            raise EOFError
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending_input = future
        # Input is wanted again: a status hint no longer applies.
        self._clear_hint()
        # EOFError after Ctrl+D or the app stopping. This task's cancellation
        # cancels the future with it: nobody waits for the line any more.
        return await future

    async def query(self, coro: Coroutine[Any, Any, _T]) -> _T | None:
        """
        Run one input's work as the foreground query: the one Ctrl+C cancels.

        The coroutine runs as a task of its own, which owns the boxes it
        opens: boxes it leaves open end when it does, echoed as
        box.finish() would.

        Returns:
            The coroutine's result, or None when Ctrl+C (or the app
            stopping) cancelled it. Once the app has stopped, or been told
            to stop, the coroutine isn't run (it's closed) and the result
            is None: a loop that calls only query() should stop on it.

        Raises:
            Whatever the coroutine raises, after its boxes are echoed. When
                the caller itself is cancelled, query() raises
                CancelledError once the coroutine has unwound, and an error
                the coroutine raises as it's cancelled goes to the
                ``thinking_prompt`` logger. Cancelled again meanwhile, it
                raises at once, and the coroutine stays the running query
                until it has unwound.
            TypeError: If given something other than a coroutine (call the
                function: query(respond(text))).
            RuntimeError: Outside ``async with session:``, or while another
                query runs (start a task for work beside the next input).
                Also when awaited on another event loop than the session's
                (see prompt_async()); the coroutine isn't run.

        Example:
            async with session:
                while True:
                    try:
                        text = await session.prompt_async()
                    except EOFError:
                        break
                    await session.query(respond(text))
        """
        if not asyncio.iscoroutine(coro):
            raise TypeError(
                f"query() takes a coroutine: call the function, as in "
                f"query(respond(text)); got {coro!r}"
            )
        run = self._app_run
        if run is None:
            coro.close()
            raise RuntimeError(
                "query() runs a query of a running session: "
                "call it inside `async with session:`"
            )
        try:
            self._check_loop("query()")
        except RuntimeError:
            coro.close()
            raise
        if run.done() or self.app.is_done:
            # Stopped, or told to stop: the query would be cancelled with
            # the app, so it isn't started. One loop turn even so: a loop
            # of queries that ignores the None must not keep the app from
            # finishing its stop (Ctrl+C couldn't reach it either).
            coro.close()
            await asyncio.sleep(0)
            return None
        return await self._run_query(coro)

    async def _run_query(self, coro: Coroutine[Any, Any, _T]) -> _T | None:
        """The foreground-query core, shared by query() and run_async's
        handlers (it doesn't check that the app runs)."""
        # Taken until the cleanup below is done, not just while the task
        # runs: the cleanup clears the slot, and another query's with it.
        if self._foreground is not None:
            coro.close()
            raise RuntimeError(
                "A query is already running: one at a time "
                "(start a task for work beside it)"
            )
        run = self._app_run  # the app's run the query belongs to
        mark = object()
        context = contextvars.copy_context()
        context.run(_QUERY_MARK.set, mark)
        # Made in that context: the query's task holds the mark, and the
        # tasks it starts inherit it.
        task: asyncio.Task[_T] = context.run(asyncio.ensure_future, coro)
        self._foreground = task
        self._query_mark = mark
        self._query_cancelled = False
        self._query_cancel_owed = False
        # The query outlives this call: its end is done when it ends.
        outlived = False
        try:
            try:
                # wait() rather than await: the query's cancellation (Ctrl+C,
                # the app stopping) and this task's own stay apart.
                await asyncio.wait({task})
            except asyncio.CancelledError:
                # This task is being cancelled, not the query: the query
                # goes too, unless it's already going (its cleanup isn't
                # cut short), and its boxes end once it has unwound.
                self._cancel_query()
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    # Cancelled again (a timeout, then shutdown): this task
                    # stops waiting, and the query keeps the slot until it
                    # has unwound, so no other query runs beside its cleanup
                    # (Ctrl+C still reaches it).
                    outlived = True
                    task.add_done_callback(lambda task: self._outlived_query_ended(task, run))
                    raise
                self._abandoned_query_ended(task)
                raise
            if task.cancelled():
                # Ctrl+C, or the app stopping: the query ends, the loop goes on.
                self._cleanup_after_handler(task, cancelled=True)
                return None
            # Its boxes are echoed before its result or its error.
            self._cleanup_after_handler(task)
            return task.result()
        finally:
            if not outlived:
                self._query_ended(run)

    def _abandoned_query_ended(self, task: asyncio.Task[Any]) -> None:
        """A query its caller was cancelled out of has unwound: its boxes
        end, and its error, with nowhere to go, is logged (not left for
        asyncio's "never retrieved")."""
        self._cleanup_after_handler(task, cancelled=True)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "Query raised while its caller was cancelled",
                exc_info=task.exception(),
            )

    def _outlived_query_ended(self, task: asyncio.Task[Any], run: asyncio.Future[Any] | None) -> None:
        """A query its caller stopped waiting for has unwound: what its end
        does, now. The slot is freed whatever ending its boxes raises, and
        the error, which nothing awaits, is logged (left to the event loop,
        prompt_toolkit stops the app on "Press ENTER to continue")."""
        try:
            try:
                self._abandoned_query_ended(task)
            finally:
                self._query_ended(run)
        except Exception:
            logger.exception("Ending a query its caller stopped waiting for failed")

    def _query_ended(self, run: asyncio.Future[Any] | None) -> None:
        """The foreground query, started in the app's ``run``, has ended: the
        slot is free, and what waited for its end happens (an exit() it
        asked for stops that run only, not a later block's)."""
        self._foreground = None
        self._query_mark = None
        self._query_cancelled = False
        self._query_cancel_owed = False
        if self._exit_after_query:
            # The query called exit(): it has ended, so the app stops.
            self._exit_after_query = False
            if run is self._app_run:
                self._exit_app()
        if self._cancel_line_pending:
            # One line after all the boxes the Ctrl+C ended, those of
            # the query's sub-tasks too.
            self._cancel_line_pending = False
            self._display.system("Operation cancelled...")
            self._invalidate()
        # Always clear the cancel flag for the next query: if the query
        # catches CancelledError and returns, or the cancel races its
        # natural end, nothing else would, and the next outer
        # cancellation would look like a Ctrl+C.
        self._user_cancelled_handler = False

    async def run_async(
        self,
        handler: InputHandler | None = None,
    ) -> None:
        """
        Run the session asynchronously.

        Args:
            handler: Callback for each input. If not provided, uses handler
                     registered with @on_input decorator. The handler decides
                     whether to use thinking mode by calling start_thinking().
                     Sync handlers block the event loop (and the UI) until
                     they return — prefer async handlers for slow work; see
                     on_input() for details.

        When the session ends, its last frame leaves out the thinking boxes
        and the status bar. The boxes nobody else will end (see the README's
        "When a Box Ends") are echoed below it. A box a live task is feeding
        is left to that task: it's echoed when the task finishes it, or else
        when the task ends.

        Raises:
            ValueError: If no handler is provided and none was registered.
            TypeError: If the handler isn't callable.

        Example:
            # Option 1: Pass handler directly
            async def handle(text):
                async with session.thinking() as box:
                    box.append("Working...\\n")
                    await asyncio.sleep(1)

            await session.run_async(handle)

            # Option 2: Use @on_input decorator
            @session.on_input
            async def handle(text):
                ...

            await session.run_async()  # Uses registered handler
        """
        effective_handler = handler if handler is not None else self._input_handler
        if effective_handler is None:
            raise ValueError(
                "No handler provided. Either pass a handler to run_async() "
                "or register one with @session.on_input decorator."
            )
        if not callable(effective_handler):
            raise TypeError(f"run_async() takes a function, got {effective_handler!r}")
        async with self:
            # The input loop runs in a task of its own: boxes a sync handler
            # opens are its own, not the app's (an app's startup box is).
            # When the app stops first (Ctrl+D, exit()), the loop ends by
            # itself: _app_stopped cancels a running handler (once: its
            # cleanup runs to the end) and wakes the prompt with EOFError.
            # Its task starts with no dialog's scopes too: the handlers it
            # runs, and their queries, are the session's work, not that of
            # a show whose button started the task entering the block.
            loop = context_without_scopes().run(
                asyncio.ensure_future, self._input_loop(effective_handler))
            try:
                # wait() rather than await: run_async()'s own cancellation
                # propagates, and the finally passes it on to the loop.
                await asyncio.wait({loop})
            finally:
                loop.cancel()
                with suppress(asyncio.CancelledError):
                    await loop

    async def _input_loop(self, handler: InputHandler) -> None:
        """run_async()'s loop: each input to the handler, until the app
        stops (EOFError), or a handler raises KeyboardInterrupt."""
        while True:
            try:
                await self._others_asked()
                text = await self.prompt_async()
                await self._run_handler(handler, text)
            except (EOFError, KeyboardInterrupt):
                return

    async def _others_asked(self) -> None:
        """Wait while another task waits in prompt_async(): one a handler
        started, asking a question of its own. It asked first, so the next
        line is its answer; the loop asks after it."""
        pending = self._pending_input
        while pending is not None and not pending.done():
            # wait() rather than await: the line (or EOFError) is the asker's.
            await asyncio.wait({pending})
            pending = self._pending_input

    async def _run_handler(
        self,
        handler: InputHandler,
        text: str,
    ) -> None:
        """Invoke the input handler with cancellation and cleanup hooks.

        A sync handler runs in this task; any boxes it left open are
        finished when it returns or raises, so the UI cannot get stuck in a
        "thinking" state. An async handler runs as the foreground query
        (_run_query): Ctrl+C cancels it, and its boxes end with it. An
        outer cancellation propagates.
        """
        # A sync handler (and the sync start of an async one) runs in this
        # task: boxes it opens are owned by it.
        caller = asyncio.current_task()
        try:
            result = handler(text)
        except Exception as e:
            self._cleanup_after_handler(caller)
            self._report_handler_error(e)
            return

        if not asyncio.iscoroutine(result):
            # Sync handler — already complete. Finish any boxes it left
            # open so the UI can't get stuck in a "thinking" state.
            self._cleanup_after_handler(caller)
            return

        try:
            await self._run_query(result)
        except Exception as e:
            # The boxes' content is echoed, then the error line.
            self._report_handler_error(e)

    def _report_handler_error(self, exc: Exception) -> None:
        """Log a handler exception with its traceback; show it on screen.

        The screen line names the exception type — str() alone renders
        KeyError('x') as just 'x'. The traceback goes to the
        ``thinking_prompt`` logger, visible once the app configures logging.
        """
        logger.error("Input handler raised", exc_info=exc)
        detail = format_exception_detail(exc)
        self.add_error(f"Handler error: {detail}")

    def _exit_app(self) -> None:
        """Exit the app unless it is not running or already exiting."""
        future = self.app.future
        if self.app.is_running and future is not None and not future.done():
            self.app.exit()

    def _cleanup_after_handler(
        self, owner: asyncio.Task[Any] | None, *, cancelled: bool = False
    ) -> None:
        """Finish the boxes the ended handler answers for.

        See ThinkingBoxManager.finish_owned_by. Their content is echoed;
        when the handler was cancelled, "Operation cancelled..." follows,
        also when only its cancelled thinking() blocks ended boxes. A cancel
        it caught and went on from says nothing.
        """
        ended = self._manager.finish_owned_by(owner)
        owed = owner is not None and owner in self._cancel_owed
        if owner is not None:
            self._cancel_owed.discard(owner)
        # The foreground query's: a cancel ended boxes in it.
        owed = owed or (owner is self._foreground and self._query_cancel_owed)
        if cancelled:
            self._announce_cancel(bool(ended) or owed)

    def run(self, handler: InputHandler | None = None) -> None:
        """
        Run the session synchronously.

        Args:
            handler: Callback for each input. If not provided, uses handler
                     registered with @on_input decorator.

        Raises:
            ValueError: If no handler is provided and none was registered.
            TypeError: If the handler isn't callable.
        """
        asyncio.run(self.run_async(handler))

    # =========================================================================
    # Properties
    # =========================================================================

    @property
    def message(self) -> AnyFormattedText:
        """Get the prompt message."""
        return self._message

    @message.setter
    def message(self, value: AnyFormattedText) -> None:
        """Set the prompt message: a str, formatted text (HTML, ANSI,
        FormattedText), or a callable returning it.

        Raises:
            ValueError: If it's none of those. The message is kept as it was.
        """
        _check_shown_text("message", value)
        self._message = value
        self._invalidate()

    @property
    def status_text(self) -> Any:
        """The status bar text, as last set. A hint the session draws in its
        place ("Busy — press Ctrl+C to cancel") isn't read back."""
        return self._status_set

    @status_text.setter
    def status_text(self, value: Any) -> None:
        """Set the status bar text: plain or formatted text (FormattedText,
        HTML, ANSI, a callable), or a Rich renderable. It replaces a hint
        the session is showing.

        Raises:
            ValueError: If it's none of those. The status is kept as it was,
                as it is when a Rich renderable raises as it's rendered.
        """
        _check_shown_text("status_text", value, rich=True)
        # Rendered before either is stored: what it reads back is what's drawn.
        shown = self._display.to_ansi(value) if _is_rich_renderable(value) else value
        self._status_set = value
        self._status_text = shown
        self._hint = None
        self._invalidate()

    # =========================================================================
    # Dialog API
    # =========================================================================

    @property
    def dialog_placement(self) -> Placement:
        """How dialogs are drawn unless the dialog (or the call) says otherwise."""
        return self._dialog_placement

    def _inline_dialog_content(self) -> AnyContainer:
        """What the layout's inline-dialog slot shows: the open inline dialog,
        rows for an open box dialog to float over, or nothing.

        A box dialog floats over the layout without asking for rows: with
        the prompt at the bottom of the terminal, it was clipped to the
        prompt's few rows. Rows here put it where an inline dialog would
        be, sharing the terminal with the rest of the layout the way an
        inline dialog does.
        """
        manager = self._dialog_manager
        if manager is None:
            return self._no_inline_dialog
        if manager.inline_view is not None:
            return manager.inline_view.container
        return self._box_dialog_room

    def _box_room(self) -> tuple[Window, int] | None:
        """The window holding a box dialog's reserved rows and the rows it
        got, if it is in the layout now and was drawn in this render, else
        None. The rest of the layout (a thinking box, a longer prompt) can
        leave it fewer than it asked for."""
        room = self._box_dialog_room
        if self._inline_dialog_content() is not room:
            return None
        drawn = self._room_control.drawn
        if drawn is None or drawn[0] != self.app.render_counter:
            return None
        return room, drawn[1]

    def _box_dialog_rows(self) -> Dimension:
        """The box dialog's rows, to reserve. Flexible down to none, so a
        dialog taller than the terminal can't overflow the layout."""
        manager = self._dialog_manager
        size = self.app.output.get_size()
        rows = manager.box_rows(size.columns, size.rows) if manager is not None else 0
        return Dimension(min=0, preferred=rows, max=rows)

    def _dialog_drawn(self, app: Application) -> None:
        """After each draw: the open dialog's (DialogManager._after_render)."""
        if self._dialog_manager is not None:
            self._dialog_manager._after_render(app)

    @property
    def _dialogs(self) -> DialogManager:
        """Get or create the dialog manager (lazy initialization)."""
        if self._dialog_manager is None:
            from .dialog import DialogManager
            self._dialog_manager = DialogManager(self)
        return self._dialog_manager

    def _resolve_placement(self, placement: Placement | None) -> Placement:
        """``placement``, or the session's dialog_placement when None (validated)."""
        check_placement(placement, optional=True)
        return placement if placement is not None else self._dialog_placement

    async def yes_no_dialog(
        self,
        title: str,
        text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
        yes_text: str = "Yes",
        no_text: str = "No",
        *,
        placement: Placement | None = None,
        max_height: int | None = None,
    ) -> bool:
        """
        Show a Yes/No confirmation dialog.

        Args:
            title: Dialog title.
            text: Dialog body text.
            yes_text: Text for Yes button (default: "Yes").
            no_text: Text for No button (default: "No").
            placement: "box" or "inline"; None (default) uses the session's
                dialog_placement.
            max_height: The most rows the dialog takes; what doesn't fit
                scrolls (see Dialog.max_height). None (default): the
                terminal's rows less the prompt's.

        Returns:
            True if Yes was clicked, False if No or Escape.

        Raises:
            RuntimeError: If the session isn't running (see show_dialog()),
                another dialog is open (one at a time), or it's awaited on
                another event loop than the session's.
            EOFError: If the session stops while the dialog is open (see
                show_dialog()).
            ValueError: If ``title`` or a button's text isn't a str,
                ``text`` isn't text, ``placement`` isn't "box", "inline" or
                None, or ``max_height`` isn't an int of at least 1 or None.

        Example:
            if await session.yes_no_dialog("Confirm", "Delete this file?"):
                delete_file()
        """
        from .dialog import _yes_no_dialog
        dialog = _yes_no_dialog(title, text, yes_text, no_text, self._resolve_placement(placement), max_height)
        return cast(bool, await self._dialogs.show(dialog))

    async def message_dialog(
        self,
        title: str,
        text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
        ok_text: str = "OK",
        *,
        placement: Placement | None = None,
        max_height: int | None = None,
    ) -> None:
        """
        Show an informational message dialog.

        Args:
            title: Dialog title.
            text: Dialog body text.
            ok_text: Text for OK button (default: "OK").
            placement: "box" or "inline"; None (default) uses the session's
                dialog_placement.
            max_height: The most rows the dialog takes; what doesn't fit
                scrolls (see Dialog.max_height). None (default): the
                terminal's rows less the prompt's.

        Raises:
            RuntimeError: If the session isn't running (see show_dialog()),
                another dialog is open (one at a time), or it's awaited on
                another event loop than the session's.
            EOFError: If the session stops while the dialog is open (see
                show_dialog()).
            ValueError: If ``title`` or ``ok_text`` isn't a str, ``text``
                isn't text, ``placement`` isn't "box", "inline" or None, or
                ``max_height`` isn't an int of at least 1 or None.

        Example:
            await session.message_dialog("Info", "Operation completed.")
        """
        from .dialog import _message_dialog
        dialog = _message_dialog(title, text, ok_text, self._resolve_placement(placement), max_height)
        await self._dialogs.show(dialog)

    async def button_dialog(
        self,
        title: str,
        text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
        options: Sequence[str],
        *,
        placement: Placement | None = None,
        max_height: int | None = None,
    ) -> str | None:
        """
        Show a dialog with one button per option.

        Args:
            title: Dialog title.
            text: Dialog body text.
            options: The options (str), each a button.
            placement: "box" or "inline"; None (default) uses the session's
                dialog_placement.
            max_height: The most rows the dialog takes; what doesn't fit
                scrolls (see Dialog.max_height). None (default): the
                terminal's rows less the prompt's.

        Returns:
            The option picked, or None if Escape was pressed.

        Raises:
            RuntimeError: If the session isn't running (see show_dialog()),
                another dialog is open (one at a time), or it's awaited on
                another event loop than the session's.
            EOFError: If the session stops while the dialog is open (see
                show_dialog()).
            ValueError: If ``options`` is empty, isn't a list or tuple of
                strs, or lists an option twice, ``title`` isn't a str,
                ``text`` isn't text, ``placement`` isn't "box", "inline" or
                None, or ``max_height`` isn't an int of at least 1 or None.

        Example:
            action = await session.button_dialog(
                "Select Action",
                "What would you like to do?",
                ["Save", "Discard", "Cancel"],
            )
            if action == "Save":
                save_file()
        """
        from .dialog import _button_dialog
        dialog = _button_dialog(title, text, options, self._resolve_placement(placement), max_height)
        return cast(str | None, await self._dialogs.show(dialog))

    async def choice_dialog(
        self,
        title: str,
        text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
        options: Sequence[str],
        default: str | None = None,
        *,
        placement: Placement | None = None,
        max_height: int | None = None,
    ) -> str | None:
        """
        Show a dialog to pick one of ``options``: a choice list in a box,
        numbered rows inline.

        Args:
            title: Dialog title.
            text: Dialog body text.
            options: The options (str) to choose from.
            default: The option selected, with the cursor on it, when the
                dialog opens (optional; the first option otherwise).
            placement: "box" or "inline"; None (default) uses the session's
                dialog_placement.
            max_height: The most rows the dialog takes; what doesn't fit
                scrolls (see Dialog.max_height). None (default): the
                terminal's rows less the prompt's.

        Returns:
            The selected option string, or None if cancelled.

        Raises:
            RuntimeError: If the session isn't running (see show_dialog()),
                another dialog is open (one at a time), or it's awaited on
                another event loop than the session's.
            EOFError: If the session stops while the dialog is open (see
                show_dialog()).
            ValueError: If ``options`` is empty, isn't a list or tuple of
                strs, or lists an option twice, ``default`` isn't one of
                them, ``title`` isn't a str, ``text`` isn't text,
                ``placement`` isn't "box", "inline" or None, or
                ``max_height`` isn't an int of at least 1 or None.

        Example:
            theme = await session.choice_dialog(
                "Select Theme",
                "Choose a color theme:",
                ["Light", "Dark", "System"],
                default="System",
            )
        """
        from .dialog import _choice_dialog
        dialog = _choice_dialog(title, text, options, default, self._resolve_placement(placement), max_height)
        return cast(str | None, await self._dialogs.show(dialog))

    async def checklist_dialog(
        self,
        title: str,
        text: AnyFormattedText | Sequence[OneStyleAndTextTuple],
        options: Sequence[str],
        default: Sequence[str] = (),
        *,
        placement: Placement | None = None,
        max_height: int | None = None,
    ) -> list[str] | None:
        """
        Show a check list: any number of options, one per line.

        Args:
            title: Dialog title.
            text: Text above the options ("" for none).
            options: The options (str) to check.
            default: Options checked at first.
            placement: "box" or "inline"; None (default) uses the session's
                dialog_placement.
            max_height: The most rows the dialog takes; what doesn't fit
                scrolls (see Dialog.max_height). None (default): the
                terminal's rows less the prompt's.

        Returns:
            The checked options in option order, or None if cancelled.

        Raises:
            RuntimeError: If the session isn't running (see show_dialog()),
                another dialog is open (one at a time), or it's awaited on
                another event loop than the session's.
            EOFError: If the session stops while the dialog is open (see
                show_dialog()).
            ValueError: If ``options`` is empty, isn't a list or tuple of
                strs, or lists an option twice, ``default`` isn't a list or
                tuple of them (a str or None), ``title`` isn't a str,
                ``text`` isn't text, ``placement`` isn't "box", "inline" or
                None, or ``max_height`` isn't an int of at least 1 or None.

        Example:
            tools = await session.checklist_dialog(
                "Tools", "Enable any:", ["search", "code", "files"], default=["search"]
            )
        """
        from .dialog import _checklist_dialog
        dialog = _checklist_dialog(title, text, options, default, self._resolve_placement(placement), max_height)
        return cast("list[str] | None", await self._dialogs.show(dialog))

    async def show_dialog(self, dialog: Dialog) -> Any:
        """
        Show a dialog and wait for its result.

        Args:
            dialog: A Dialog, built with arguments or a subclass instance.

        Returns:
            The result value set by the dialog (a button, Escape or Ctrl+C).

        Raises:
            RuntimeError: If the session isn't running: call it inside
                ``async with session:``, or while run() or run_async()
                runs (e.g. from an input handler or a task it started).
                Also if another dialog is open (one at a time), or this one
                is open or closing in another session, or when awaited on
                another event loop than the session's (a thread's own: see
                prompt_async()).
            EOFError: If the session stops while the dialog is open, as
                prompt_async() raises it. A dialog the running query (a
                run_async() handler, or what query() runs) awaits, itself or
                through the tasks it awaits, is cancelled with it instead:
                the session stopping cancels the query. A query Ctrl+C
                already cancelled isn't cancelled again, so a dialog in its
                cleanup gets EOFError.
            TypeError: If ``dialog`` isn't a Dialog, or its fields or
                buttons, set after it was made or a subclass's own, aren't
                a sequence of fields or of ButtonConfigs (get_buttons()'s
                result too).
            ValueError: If the dialog has nothing to focus, its placement
                isn't 'box' or 'inline', its title, body, escapable,
                max_height, width or align_values (set after it was made,
                or a subclass's own) isn't one it takes, or a value its
                ``values=`` gives a field (read again at each show) isn't
                one the field takes.

        Example (built with arguments):
            from thinking_prompt import ButtonConfig, Dialog

            result = await session.show_dialog(Dialog(
                title="Custom",
                body="Choose an option:",
                buttons=[
                    ButtonConfig("Option A", result="a"),
                    ButtonConfig("Option B", result="b"),
                ],
            ))

        Example (subclass):
            from prompt_toolkit.widgets import Label

            from thinking_prompt import ButtonConfig, Dialog

            class MyDialog(Dialog):
                title = "My Dialog"

                def build_body(self):
                    return Label("Custom content")

                def get_buttons(self):
                    return [ButtonConfig("OK", result=True)]

            result = await session.show_dialog(MyDialog())
        """
        return await self._dialogs.show(dialog)

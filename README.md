# thinking-prompt

[![PyPI](https://img.shields.io/pypi/v/thinking-prompt)](https://pypi.org/project/thinking-prompt/)
[![Python](https://img.shields.io/pypi/pyversions/thinking-prompt)](https://pypi.org/project/thinking-prompt/)
[![CI](https://github.com/shoom1/thinking-prompt/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shoom1/thinking-prompt/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/pypi/l/thinking-prompt)](https://github.com/shoom1/thinking-prompt/blob/main/LICENSE)

A prompt_toolkit extension that adds "thinking boxes" above the prompt, for
streaming what an AI model is thinking or doing as it happens. Use it for your
own agent CLI, or any CLI that runs long tasks: thinking boxes, dialogs and
form fields on a prompt that stays inline, in the terminal's scrollback.

0.5 is the first Beta: code written for it runs on every 0.5.x release
(see [Stability](#stability)).

![Demo](img/demo.gif)

## Features

- **Thinking boxes**: stream text into a box above the prompt as it arrives.
  It keeps the newest lines in view, Ctrl+T shows it all, and its content
  stays in the transcript when it ends.
- **Several at once**: boxes run side by side, each finished on its own,
  ordered by `order=`.
- **Animated header**: a spinner, and a title you can change while it runs.
- **Your loop or a handler**: `run_async(handler)` calls your handler for
  each line, or own the loop with `async with session:`, `prompt_async()`
  and `query()`. Ctrl+C cancels the running work, not the app, and lines
  typed meanwhile can queue.
- **Dialogs**: yes/no, buttons, a choice list, a checklist or your own,
  drawn as a box or inline under the prompt.
- **Form fields**: text, checkbox, select, dropdown, checklist, radio and
  choice fields on any dialog, so a settings dialog is a few lines.
- **Rich output**: markdown, syntax-highlighted code and Rich renderables, in
  the transcript or inside a box.
- **Themes**: the terminal's own colors by default, so light and dark
  terminals both look right; fixed dark and light palettes and mono too,
  switchable at runtime, and `NO_COLOR` is honored.
- **Light on the terminal**: no full screen, and the screen is redrawn only
  when something changes, so an idle prompt costs no CPU.
- **Typed, one dependency**: `prompt_toolkit`, plus optional `rich` and
  `pygments`.

## Installation

```bash
pip install thinking-prompt
```

For markdown and code highlighting support (Rich 13.7 or later, and
Pygments):
```bash
pip install "thinking-prompt[all]"
```

Requires Python 3.10 or later; tested on 3.10–3.14. CI runs the tests on
Linux, macOS and Windows; the UI is tested by hand in macOS terminals. The
session reads its keys from a terminal, not from piped input.

## Quick Start

```python
import asyncio
from thinking_prompt import ThinkingPromptSession, AppInfo

async def main():
    app_info = AppInfo(name="MyApp", version="1.0.0")
    session = ThinkingPromptSession(app_info=app_info, message=">>> ")

    @session.on_input
    async def handle(text: str):
        if not text.strip():
            return

        # Use context manager for clean thinking management
        async with session.thinking() as box:
            box.append("Processing...\n")
            await asyncio.sleep(0.5)
            box.append("Done!\n")

        session.add_response(f"You said: {text}")

    await session.run_async()

if __name__ == "__main__":
    asyncio.run(main())
```

> **Note — input handlers run on the event loop.** A synchronous handler
> blocks the UI for its entire duration: the screen freezes, the spinner
> stops, and Ctrl+C is not processed until it returns. Use an `async`
> handler for anything that takes time, and wrap blocking calls with
> `await asyncio.to_thread(...)` so the UI stays responsive (see
> [Threads](#threads) for what a thread may call).

## Use with a model

Stream a model's thinking into a box and print its answer when it's done.
With Claude (`pip install anthropic`), the Quick Start's handler becomes:

```python
from anthropic import AsyncAnthropic

client = AsyncAnthropic()  # reads ANTHROPIC_API_KEY
history = []

@session.on_input
async def handle(text: str):
    if not text.strip():
        return
    turn = {"role": "user", "content": text}
    async with session.thinking(title="Thinking") as box:
        async with client.messages.stream(
            model="claude-sonnet-5-5",
            max_tokens=16000,
            thinking={"type": "adaptive", "display": "summarized"},
            messages=[*history, turn],
        ) as stream:
            async for event in stream:
                if event.type == "thinking":
                    box.append(event.thinking)
            reply = await stream.get_final_message()
    history.extend([turn, {"role": "assistant", "content": reply.content}])
    answer = "".join(b.text for b in reply.content if b.type == "text")
    session.add_response(answer, markdown=True)
```

When the reply is done the box closes, leaving the thinking (its last lines,
if it's long) in the transcript above the answer. Ctrl+C cancels the handler,
which closes the stream, and the unanswered turn stays out of `history`.
`examples/claude_chat.py` is the whole program.

## Concepts

- **The session** (`ThinkingPromptSession`) runs inline in the terminal:
  the prompt and a status bar at the bottom, and above them the
  transcript, in the terminal's own scrollback.
- **The transcript** is what the session printed: your input, answers
  (`add_response()`), messages, and the boxes that ended.
- **A thinking box** is a live area above the prompt that you write to
  while work runs. When it ends, what it showed goes into the transcript.
- **The query** is the work running for one input: the handler that
  `run_async()` calls, or the coroutine you pass to `query()` in your own
  loop. Ctrl+C cancels it, and the session goes on.

Every class and method documents its options and errors in its
docstring: `help(ThinkingPromptSession)`.

## Key Bindings

| Key | Action |
|-----|--------|
| Ctrl+T | Expand/collapse all thinking boxes (while one is open) |
| Ctrl+C | Cancel the running handler or query, and the lines queued behind it; at an idle prompt, clear the line; at a dialog, close it as Escape does (the handler goes on). Never exits |
| Ctrl+D | Exit, at an empty prompt with nothing running (Ctrl+C stops it first) |

Rebind Ctrl+T with `expand_key=` (see [Session Options](#session-options)), to any key but the session's own: Ctrl+C, Ctrl+D and Enter.

Your own keys go on `session.app.key_bindings`, a prompt_toolkit
`KeyBindings`. They work at the prompt, while a handler runs and in a
dialog (a dialog's own keys come first there):

```python
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.key_binding import KeyBindings

keys = session.app.key_bindings
assert isinstance(keys, KeyBindings)  # typed as prompt_toolkit's any bindings

@keys.add("c-r")
def insert_last_command(event):
    buffer = event.app.layout.get_buffer_by_name(DEFAULT_BUFFER)  # the input line
    if buffer is not None:
        buffer.insert_text("git status")
```

Ctrl+C, Ctrl+D and Enter bound there stop doing what the table says.

An exit command such as `/exit` is your app's: end your loop on it (see
[Your Own Loop](#your-own-loop)), or call `session.exit()` from a handler:
the handler runs to its end, then the session stops. Called from anywhere
else (a task, a dialog's button), `exit()` stops the session at once,
cancelling a running handler.

## Guide

### ThinkingPromptSession

```python
session = ThinkingPromptSession(
    message=">>> ",              # Prompt message
    app_info=AppInfo(...),       # Startup banner (none without it)
    thinking_max_lines=15,       # Max lines when collapsed
    enable_status_bar=True,      # Show status bar
    echo_input=True,             # Echo user input to console
    complete_while_typing=False, # Completions as you type (True), or on Tab
    completions_menu_height=5,   # Max rows in completions popup
)
```

Every argument after `message` is keyword-only; keys and the thinking
header are under [Session Options](#session-options). Arguments are
checked when they're passed, here and everywhere else: a bad value raises
`ValueError`, and an object of the wrong kind `TypeError`.

### Thinking API

**Context Manager (recommended):**
```python
async with session.thinking(title="Processing") as box:
    box.append("Step 1...\n")
    await asyncio.sleep(0.5)
    box.append("Step 2...\n")
# Automatically finishes when exiting context
```

**Manual control:**
```python
box = session.start_thinking(title="Processing")
box.append("Processing...\n")
await asyncio.sleep(0.5)

# Finish this box: its text is printed above the prompt
# (echo=False drops it instead)
box.finish()
```

To show text you already hold, pass a content callback instead: the box
re-reads it every 0.1 s while it's drawn. `box.text` reads it, and
writing to such a box raises `TypeError`:

```python
status = {"line": "starting"}
box = session.start_thinking(lambda: status["line"], title="Watching")
status["line"] = "step 2"   # shown at the next poll
box.finish()
```

### When a Box Ends

A box's content is kept however it ends, and printed to the transcript as
a normal finish prints it:

- **Cancelled** (Ctrl+C, or its task is cancelled): the content, then one
  `Operation cancelled...` line.
- **The handler raises**: the content, then the error line. A query's
  error is raised by `query()`, after the content.
- **Left open** by a task that returns: finished as `box.finish()` would.

A box belongs to the task that opened it. The session ends it only when
nobody else will: when that task ends, at Ctrl+C at an idle prompt, or at
exit. A box a live task is still feeding is that task's to end.

`box.is_finished` tells whether a box is done. `finish()` again returns
the same text without printing it twice, and writes to a finished box are
dropped. `session.is_thinking` is True while any box is open, a background
task's too. Ctrl+T expands or collapses all open boxes together.

### Your Own Loop

`run_async(handler)` owns the loop and calls your handler for each input.
To own the loop yourself, with the conversation's state in its variables,
run the session with `async with` and ask it for each input:

```python
async with session:                        # the app runs until the block ends
    while True:
        try:
            text = await session.prompt_async()
        except EOFError:                       # Ctrl+D, exit(), or stdin closed
            break
        if text.strip() in ("/exit", "/quit"):
            break
        await session.query(respond(text))     # Ctrl+C cancels this, not the loop
```

`prompt_async()` raises `EOFError` on Ctrl+D at an idle prompt, after
`exit()`, and when stdin closes; the block then ends normally.

`query()` runs one input's work as the query: Ctrl+C cancels it, not the
loop, and boxes it leaves open end with it. It returns the coroutine's
result, or `None` if it was cancelled or the app stopped, and lets its
errors through. Inside a query, `prompt_async()` asks a follow-up
question. A task running beside the loop asks with a dialog instead: the
prompt's next line belongs to the loop.

To tell a finished query from a cancelled one, have the coroutine return
a value: `None` then means cancelled. `examples/claude_chat.py` keeps a
cancelled reply out of its history that way. Work your loop does itself,
outside `query()`, can't be stopped by a key: run work you may need to
stop with `query()`.

Lines typed while the app starts are kept and come first, as in a shell.
A line typed while a query runs is refused by default (`Busy`). With
`ThinkingPromptSession(input_while_busy="queue")` it waits under the
prompt and runs next; Up on an empty prompt takes it back to edit, and
Ctrl+C drops the queued lines with the query it stops. A follow-up
question takes the oldest queued line as its answer.

`session.has_queued_input` is True while a queued line waits;
`prompt_async()` returns it next, without waiting. So a loop can take
all of them as one request:

```python
text = await session.prompt_async()
while session.has_queued_input:            # lines typed meanwhile, in order
    text += "\n" + await session.prompt_async()
await session.query(respond(text))
```

Which lines to merge is the app's call: a queued `/clear` followed by
`hello` shouldn't go out as one message.

To run queries side by side, start a task per input instead of calling
`query()`. Each is background work: Ctrl+C at the prompt leaves it, and
its boxes end when it does. An error it raises has nowhere to go (its
boxes end as if it had finished, and asyncio says nothing until the app
exits), so report it:

```python
def report(job: asyncio.Task) -> None:
    if not job.cancelled() and job.exception() is not None:
        session.add_error(f"Background job failed: {job.exception()!r}")

job = asyncio.create_task(respond(text))   # keep a reference to it
job.add_done_callback(report)
```

### Threads

The session runs on its asyncio event loop, and its calls belong there,
with two exceptions: a box's writes work from any thread, and so does
`session.exit()`. A worker thread can stream into a box the loop opened
(`append`, `set_line`, `clear`, `append_rich`, `set_line_rich`,
`set_title`) and read it (`text`, `len(box)`, `is_finished`). Opening and
finishing boxes, the `add_*` methods, `status_text`, dialogs,
`prompt_async()` and `query()` run on the loop. Dialogs, `prompt_async()`
and `query()` awaited on a thread's own event loop raise `RuntimeError`:
hand them to the session's loop with
`asyncio.run_coroutine_threadsafe(coro, loop)`.

Run the blocking part in a thread, and the rest after it, on the loop:

```python
async with session.thinking(title="Indexing") as box:
    await asyncio.to_thread(index_files, box)   # index_files calls box.append()
session.add_success("Indexed")
```

A thread of your own can tell the loop it's done, with
`loop.call_soon_threadsafe(done.set)` on an `asyncio.Event` the loop
awaits, and the loop finishes the box.

### Long Content

A collapsed box shows at most `max_lines` rows (session default:
`thinking_max_lines`). When content overflows, it keeps the **newest**
rows under a `+N earlier lines... ctrl-t to expand` hint, so a stream
stays visibly live; Ctrl+T expands it. When the box finishes, the
transcript keeps what it showed.

A box keeps everything written to it, whatever it shows: Ctrl+T shows it
all, and `box.text` returns it. For output with no end (a log, a long
stream), finish the box and start a new one now and then, or feed it from
a content callback that keeps only what you want shown.

To stream an answer and keep all of it, let the box show it as it comes,
and print it whole when it's done:

```python
async with session.thinking(title="Answering", echo=False) as box:
    async for chunk in stream:
        box.append(chunk)
session.add_response(box.text, markdown=True)   # all of it, as markdown
```

For content whose first lines matter most — a task list, a plan — keep the
head instead:

```python
tasks = session.start_thinking(title="Tasks", max_lines=10, overflow="head")
# or: async with session.thinking(overflow="head") as box: ...
```

### Processing Indicators

`max_lines=0` makes a box its title line only: the spinner and the title,
no rows under them. It says something is running without taking the
screen. Text written to it shows when the boxes are expanded (Ctrl+T), and
isn't echoed when it finishes: the echo keeps what the box showed.

```python
async with session.thinking(title="Loading models", max_lines=0):
    await load_models()
```

`thinking_max_lines=0` makes every box an indicator unless it sets its own
`max_lines`.

`border=False` leaves out the header's line, for any box: just the spinner
and the title, at the left edge (`⠋ Loading models`, not
`── ⠋ Loading models ──────`). `thinking_border=False` does it for every box
that doesn't say.

### Multiple Thinking Boxes

Boxes run side by side, each finished on its own. `order` sets where a
box sits (higher is closer to the prompt). They share the rows above the
prompt: on a short screen they shrink, and the ones farthest from the
prompt are left off the top.

```python
# Task list pinned near the prompt
tasks = session.start_thinking(title="Tasks", order=100, max_lines=10)
tasks.append_rich("[dim]  ○ Download[/dim]\n")
tasks.append_rich("[dim]  ○ Process[/dim]\n")
tasks.append_rich("[dim]  ○ Report[/dim]\n")

# Each step gets a detail box above the task list
tasks.set_line_rich(0, "[bold cyan]  ⟳ Downloading…[/bold cyan]")
dl = session.start_thinking(title="Download", max_lines=2)
for pct in range(0, 101, 20):
    dl.set_line(0, f"  {pct}% complete")
    await asyncio.sleep(0.3)
dl.finish(echo=False)
tasks.set_line_rich(0, "[green]  ✓ Download[/green]")
# ... the other steps alike, then:
tasks.finish(echo=False)
```

### Styled Content and In-Place Updates

`append_rich()` and `set_line_rich()` take [Rich markup](https://rich.readthedocs.io/)
or a renderable (a `Panel` or `Table` is laid out at the terminal's
width), as in the task list above. `set_line()` replaces one line in place
(`-1` is the last), and `set_title()` changes the header:

```python
async with session.thinking(title="Downloading") as box:
    box.append("Progress: 0%\n")
    for i in range(1, 101):
        box.set_line(-1, f"Progress: {i}%")
        box.set_title(f"Downloading {i}%")
        await asyncio.sleep(0.02)
```

Output that's colored already (`pytest --color=yes`, `git log --color`)
goes in a box made with `content_format="ansi"`, so its escape codes show
as colors, not as text:

```python
async with session.thinking(title="pytest", content_format="ansi") as box:
    async for line in proc.stdout:
        box.append(line.decode(errors="replace"))
```

### Output Methods

```python
# Plain text response
session.add_response("Hello, world!")

# Markdown (requires Rich 13.7 or later: the rich extra)
session.add_response("# Title\n- Item 1\n- Item 2", markdown=True)

# Syntax-highlighted code (requires pygments)
session.add_code("def hello(): return 'world'", language="python")

# Status bar text
session.status_text = "Ready"                  # Plain text
from rich.text import Text
session.status_text = Text.from_markup("[bold]Processing[/bold]")  # Rich renderable

# Status messages
session.add_success("Operation completed")
session.add_warning("Rate limit approaching")
session.add_error("Connection failed")
session.add_system("Connecting to server...")
```

The four status messages take what `add_response()` takes, a str or
formatted text (`add_error(HTML("<b>disk</b> full"))`). For an exception,
`add_error(str(exc))`.

`session.status_text` reads back what you set, a Rich renderable too. The
session sometimes shows a hint in its place (when Enter is pressed while
a query runs, say); your status comes back when the hint no longer
applies.

A link, in markdown or Rich's `[link=…]` markup, prints as its text and
then its URL: `the docs (https://…)`. What the session prints reaches the
terminal without control sequences other than colors, so text in it (a
model's answer) can't set the window title or the clipboard.

### Errors and Logging

An exception in a handler is shown as `[ERROR] Handler error: KeyError:
'x'`, and logged with its traceback to the `thinking_prompt` logger. The
library adds no log output of its own. To see tracebacks, configure
logging to a file, since stderr would draw over the UI:
`logging.basicConfig(filename="app.log", level=logging.ERROR)`.

### Dialogs

Dialogs open over a running session: from an input handler, inside
`async with session:`, or from a task started while it runs. On a session
that isn't running they raise `RuntimeError`. If the session stops while
one is open, awaiting it raises `EOFError`, as `prompt_async()` does (a
dialog the running query awaits is cancelled with the query instead).

One dialog is open at a time: opening another while one is open raises
`RuntimeError`. Background tasks that may ask at the same moment (two tool
calls each asking for approval, say) can share an `asyncio.Lock`:

```python
dialog_lock = asyncio.Lock()

async def approve(tool: str) -> bool:
    async with dialog_lock:
        return await session.yes_no_dialog("Approve", f"Run {tool}?")
```

```python
# Yes/No confirmation
if await session.yes_no_dialog("Confirm", "Delete this item?"):
    delete_item()   # Yes; No and Escape give False

# Message dialog
await session.message_dialog("Info", "Operation completed!")

# One button per option
action = await session.button_dialog("Action", "What to do?", ["Save", "Discard", "Cancel"])

# One option from a list (a ChoiceField)
theme = await session.choice_dialog("Theme", "Choose:", ["Light", "Dark", "System"])

# Custom dialog
from thinking_prompt import Dialog, ButtonConfig
result = await session.show_dialog(Dialog(
    title="Custom",
    body="Choose an option:",
    buttons=[
        ButtonConfig("Option A", result="a"),
        ButtonConfig("Option B", result="b"),
    ],
))
```

A button either returns a fixed `result` or runs a `handler`, which decides
what happens: `set_result(...)` or `cancel()` closes the dialog, and doing
nothing keeps it open (while input is invalid, say). A handler is a regular
function. To run async work, start a task in a named function, keep a
reference to it, and return `None`:

```python
background = set()

def save():
    task = asyncio.create_task(save_all())
    background.add(task)
    task.add_done_callback(background.discard)

ButtonConfig("Save", handler=save)
```

A handler that returns an awaitable (`lambda: asyncio.create_task(...)`)
is reported as an error, and a task it already started still runs.

A handler can start work that calls `set_result()` later, a check, say.
If a `ButtonConfig` handler started the work as an asyncio task, its
`set_result()` answers nothing once that show has closed, even if the
same `Dialog` is open again. This covers the tasks those tasks start,
`asyncio.to_thread()`, and the loop callbacks a handler registers
(`loop.call_later()`, a future's `add_done_callback()`, also one on a
`run_in_executor()` future). A thread must not call `set_result()`
itself: post it to the loop with
`loop.call_soon_threadsafe(dialog.set_result, value)`. Called in the
thread, it answers only when something else wakes the loop, and in
asyncio's debug mode (`python -X dev`) it raises `RuntimeError` in the
thread, after which the dialog can't be answered, closed or cancelled.
A result a `threading.Thread` or `run_in_executor()` posts, or a key
handler of a widget of your own in the `body` sets, answers whichever
show of the `Dialog` is open, even when a `ButtonConfig` handler started
the work. (Where a thread inherits its context, as in Python 3.14's
`-X thread_inherit_context=1` and the free-threaded build, a thread a
handler starts, and a `call_soon_threadsafe()` it makes, answer nothing
once the show has closed. An executor's threads keep the show that first
started them, so a kept `Dialog`'s later shows get no answer from them.)
Give such work a new `Dialog` for each show.

For a form, give the dialog
`fields` and read what they hold with `dialog.values`; for other content,
pass any prompt_toolkit container as `body`, or subclass `Dialog` and
override `build_body()` / `get_buttons()`:

```python
from thinking_prompt import ButtonConfig, Dialog, TextField

class LoginDialog(Dialog):
    title = "Login"
    fields = [TextField("user", "Username")]

    def get_buttons(self):
        return [
            ButtonConfig("Login", handler=self.login),
            ButtonConfig("Cancel", handler=self.cancel),
        ]

    def login(self):
        if self.values["user"]:  # stays open while empty
            self.set_result(self.values["user"])

name = await session.show_dialog(LoginDialog())
```

Escape closes any dialog and returns `None` (or the dialog's
`escape_result`). So does an Escape read together with a letter
(Alt+letter, or a letter typed right after Escape); one read together with
an arrow (Alt+arrow) is ignored. To require a button press (or Ctrl+C)
instead, pass `escapable=False` to `Dialog(...)`, or set
`escapable = False` on a subclass. A dialog reads Escape at once: while
one is open, the wait that tells a lone Escape from the start of another
key (an arrow sends Escape and more) is 0.05 s, not the usual 0.5 s. On a
slow connection, the parts of a key that arrive more than 0.05 s apart can
read as Escape, which closes the dialog. The usual waits come back when it
closes; a `timeoutlen` or `ttimeoutlen` your app sets meanwhile stays.

A dialog takes no keys until it has been drawn. While a "Terminal too
small" notice stands in for it (or prompt_toolkit's own "Window too small",
which a dialog with no room can show instead), it takes only Escape (if
it's escapable) and Ctrl+C.

After its first draw, and after it's drawn again following a notice, a
dialog ignores the keys that answer it (Enter, Space, Escape, Ctrl+C,
letters, digits, a paste) until 0.4 s pass with no key. So a sentence
typed on as an approval opens, or an Enter pressed twice, can't answer it.
The arrows, Home/End, PgUp/PgDn, Tab and Shift+Tab move meanwhile, and
they count as keys for the 0.4 s. Left and Right on a `CheckboxField` or
`SelectField` change its value, so there they're ignored meanwhile too;
elsewhere (between buttons, say) they move. A widget of your own in the
`body` whose moving keys change its value (prompt_toolkit's
`RadioList(select_on_focus=True)`, from 3.0.52, where Up and Down pick)
does so while the dialog settles: only the library's fields wait. This
wait assumes asyncio's own event loop: under uvloop, a loop held up (by
blocking code, say) can end it before keys already typed are read.

For 0.4 s after a field edit ends, Escape and Ctrl+C are ignored, so a
second one doesn't close the form. On an inline dialog with the cursor on
a row, so are the number keys of its actions, which would run one (Save,
say) with the edit just made. Other keys act at once, and a form can be
filled at a normal pace. An ignored key doesn't extend the 0.4 s, and an
Escape read together with a letter is ignored with it.

Ctrl+C closes a dialog as Escape does, with its `escape_result`, and an
`escapable=False` one too (also under the notice). It waits as Escape
does: ignored during the dialog's 0.4 s wait, and for 0.4 s after a field
edit ends; in a field edit it ends the edit. The handler or query that
awaits the dialog isn't cancelled: `show_dialog()` returns
`escape_result`, and its code goes on. A second Ctrl+C, at the prompt,
stops it. A dialog a background task shows closes the same way, and the
line typed at the prompt under it stays. Take `escape_result` as the
user's no: a handler that asks again on it, or opens dialog after dialog,
can't be stopped from the keyboard (each Ctrl+C closes one dialog; only
one at the prompt stops the handler).

After a dialog closes, Enter at the prompt does nothing until the user
types a key or 0.4 s pass with no key (also after a dialog the user saw
only as its notice): what they type meanwhile is kept,
and Enter then sends the whole line.

Two-key bindings (Ctrl+X Ctrl+K) work in a dialog once it has settled;
before that, their first key is ignored like any key that answers it. A key
binding you add with `eager=True` outranks a dialog's keys, also while it
settles (one on `Keys.Any` doesn't). A `Dialog` shows in one place at a
time: showing one whose last show hasn't finished closing raises
`RuntimeError`.

A headless test that types at a dialog (through a prompt_toolkit pipe
input) waits for the dialog's first draw, then 0.5 s, before a key that
answers it:

```python
from prompt_toolkit.enums import DEFAULT_BUFFER

drawn = asyncio.Event()

def on_render(app):
    if not app.layout.has_focus(DEFAULT_BUFFER):  # a dialog has the keys
        drawn.set()

session.app.after_render += on_render
pipe.send_text("deploy\r")  # your handler asks with a dialog
await drawn.wait()
await asyncio.sleep(0.5)
pipe.send_text("\r")  # presses its focused button
```

For a second dialog, call `drawn.clear()` right after the `send_text()`
that answers the first, then wait again as above: `drawn` is still set
from the first draw.

Before an Escape, or an inline dialog's number key, wait 0.6 s after the
key that ends a field edit (Enter or Escape); other keys don't need it.

A `Dialog` needs something to take keyboard focus: a button, a field, or
a focusable body (a `TextArea`, say). Otherwise `show_dialog()` raises
`ValueError`. Its other options are in `help(Dialog)`.

A dialog that doesn't fit scrolls: ↑↓ read its body line by line, and
PgUp/PgDn page where the keyboard has them. `max_height=` caps its rows
(every helper takes it). A box dialog's buttons wrap onto more rows on a
narrow terminal, and a terminal too small for the box shows a notice with
the size it needs until it's big enough.

### Inline dialogs

Any dialog can also be drawn inline: plain rows under the prompt, above
the status bar, where a box dialog would sit. Its buttons become a
numbered list:

```
 Delete 3 files?
 This can't be undone.

 ❯ 1. Delete
   2. Keep

 ↑↓ navigate · Enter select · Esc cancel
```

Choose per session, per dialog, or per call:

```python
from thinking_prompt import ButtonConfig, Dialog, ThinkingPromptSession

session = ThinkingPromptSession(dialog_placement="inline")   # default: "box"

ok = await session.yes_no_dialog("Delete?", "3 files", placement="box")   # this call only
buttons = [ButtonConfig("A", result="a"), ButtonConfig("B", result="b")]
await session.show_dialog(Dialog("Pick", "Which one?", buttons, placement="inline"))
```

One cursor walks every row: ↑↓ move (Tab / Shift+Tab too), Enter runs the
highlighted action, 1–9 run an action directly (not for 0.4 s after a
field edit ends), Esc closes an escapable dialog. Fields are edited in
place: ←→ change a selector, Enter opens a dropdown's menu, Space toggles a
checkbox, Enter edits a text field.

Check, radio and choice lists show one option per line, in both styles:

```python
from thinking_prompt import ButtonConfig, ChecklistField, ChoiceField, Dialog, RadioField

tools = await session.checklist_dialog(
    "Tools", "Enable any:", ["search", "code", "files"], default=["search"],
)   # the checked options, or None if cancelled

dialog = Dialog("Settings", fields=[
    ChecklistField("tools", "Tools", options=["search", "code"]),
    RadioField("mode", "Mode", options=["fast", "careful"], default="fast"),
    ChoiceField("theme", "Theme", options=["dark", "light"]),
])
dialog.buttons = [ButtonConfig("Done", handler=lambda: dialog.set_result(dialog.values))]
values = await session.show_dialog(dialog)   # {"tools": [], "mode": "fast", "theme": "dark"}
```

`width` applies to box dialogs only. To ask something before the session
starts or after it ends, use prompt_toolkit's own `choice()`
(prompt_toolkit 3.0.52 or later).

### Form fields

Any dialog can hold form fields, under its body. `dialog.values` holds what
they're set to, by key; a button handler returns it. `values=` gives the
fields their starting values, so a settings dialog is a few lines:

```python
from thinking_prompt import (
    ButtonConfig, CheckboxField, Dialog, DropdownField, TextField,
)

SETTINGS = [
    DropdownField("model", "Model", options=["gpt-4", "o1"]),
    CheckboxField("stream", "Stream responses"),
    TextField("name", "Name", description="Shown to others"),
]

dialog = Dialog(
    "Settings",
    fields=SETTINGS,
    values=config,     # starting values by key; keys that aren't fields are ignored
    buttons=[
        ButtonConfig("Save", handler=lambda: dialog.set_result(dialog.values)),
        ButtonConfig("Cancel"),
    ],
    width=60,
)
values = await session.show_dialog(dialog)   # every field's value, or None
if values is not None:
    config.update(values)
```

A field missing from `values=` starts at its `default`. A `TextField`
shows any value as text (a port number, say), and once edited it comes
back as a `str`: convert it where you store it. Each show starts afresh
from `values=` or the defaults, so a dialog can be kept and shown again.
Fields are frozen, so a list of them can be a subclass's `fields` class
attribute.

| Field | Shows | Keys |
|---|---|---|
| `DropdownField` | The value with `▼`; Enter opens a menu of the options under it, in a box and inline | Enter (or Space) to open, ↑↓ to choose, Enter to keep, Escape to put the old value back |
| `SelectField` | A `◀ value ▶` selector | ←→ (or Space) to step through the options |
| `TextField` | Text, edited in place (`password=True` shows dots) | Enter to edit, Enter/Escape to keep/drop the edit |
| `CheckboxField` | `true` / `false` | Space, Enter or ←→ to toggle |
| `ChecklistField` | One `[x]` option per line; value: the checked ones, in option order | ↑↓ between options, Space/Enter to toggle |
| `RadioField` | One `(•)` option per line; value: the picked one | ↑↓ between options, Space/Enter to pick |
| `ChoiceField` | A list like prompt_toolkit's `choice()`: no marks, the pick in the accent color; value: the picked one | ↑↓ between options, Space/Enter to pick. As a dialog's only field, Enter also presses the first button |

Every field takes `key`, `label`, `description` and `default`; options
are a list or tuple of distinct strs (`help()` on a field lists its
checks). In a box, ↑↓ move a row at a time and Tab / Shift+Tab a field at
a time; inline, one cursor walks the rows and the actions.
`align_values` places the values: after the longest label (`"labels"`,
the default), at the row's right edge (`"right"`), or at a column you
give.

A button's `style` is a prompt_toolkit style string
(`"bg:ansired fg:ansiwhite bold"`, not Rich's `"bright_red"`). Give it
both colors: a text color alone is drawn on the theme's button color. In
a box, focus swaps the button's colors; inline, the style colors the
action's row.

### Session Options

```python
from thinking_prompt import Spinner, ThinkingPromptSession

session = ThinkingPromptSession(
    # Keys
    expand_key="c-t",            # Ctrl+T expands/collapses thinking boxes

    # Thinking boxes
    thinking_title="Thinking",   # Header title of boxes started without one
    thinking_border=True,        # The line in each box's header (False: title only)
    spinner=Spinner.DOTS,        # Spinner.LINE, Spinner.ELLIPSIS, your own, or None
    spinner_position="before",   # "before" or "after" the title
    thinking_echo=True,          # Echo a finished box to the console (False: drop it)

    # Input
    input_while_busy="refuse",   # Enter while a query runs: "refuse" or "queue" it
)
```

A `Spinner` is its frames and the seconds each is shown:
`Spinner(("◐", "◓", "◑", "◒"), interval=0.15)`; one frame (`("●",)`) makes
a static mark.

When the terminal is resized, the session clears the screen and its
scrollback and prints the transcript again, as `set_theme(repaint=True)`
does. Shell output from before the session, and anything printed outside
it (plain `print()`), doesn't come back. The transcript is unbounded by
default, and a repaint takes about 2 ms per markdown answer; for long
sessions, bound it:

```python
session = ThinkingPromptSession(transcript_limit=1000)  # max transcript entries
```

### AppInfo

The banner printed when the session starts:

```python
from thinking_prompt import AppInfo

app_info = AppInfo(
    name="MyApp",
    version="1.0.0",
    welcome_message="Welcome to MyApp!",  # Optional; replaces the name/version box
)
session = ThinkingPromptSession(app_info=app_info)
```

`welcome_message` can also be a callable, called each time the banner
prints, returning a str, a Rich renderable or formatted text. Leave
`app_info` out for no banner.

## Theming

The default theme follows the terminal: it uses the 16 named ANSI colors,
which the terminal maps to its own palette, and paints no backgrounds
(selections show in reverse video). So it looks right on light and dark
terminals alike, as git or ls do. Three more are built in, selectable by
name:

```python
session = ThinkingPromptSession(theme="dark")   # or "light", "mono", "terminal"
```

- `terminal` — the default: named ANSI colors, the terminal's own palette
- `dark` — a fixed palette for dark terminals (0.4's default look), with
  backgrounds on the status bar, dialogs and menus
- `light` — a fixed palette for light terminals
- `mono` — attributes only (bold/italic/reverse), rendered without color

A fixed palette assumes the terminal's background: `light` on a dark
terminal (or `dark` on a light one) is hard to read. `NO_COLOR`
(non-empty, see no-color.org) drops the colors of any theme, keeping bold
and italic; selections and the focused button then show in reverse video,
as they do in `mono`.

Custom themes are `ThinkingPromptStyles` instances (`theme=` accepts them
too). Every element's style derives from the `color_*` tokens, so
overriding tokens restyles the whole UI; an empty token (`""`) is the
terminal's own color. Tweak a built-in theme with `dataclasses.replace`:

```python
import dataclasses
from thinking_prompt import ThinkingPromptStyles

styles = dataclasses.replace(ThinkingPromptStyles.light(), color_accent="#c2410c")
session = ThinkingPromptSession(theme=styles)
```

Element fields you set explicitly (`error_message="fg:ansired bold"`, in
prompt_toolkit's style format) win over the tokens;
`styles.to_style_dict()` shows the result. The `markdown_*` fields are
Rich style strings (`markdown_link="bold red on white"`), since Rich draws
markdown.

Code highlighting — fenced code in markdown and `add_code()` alike —
follows the theme's `code_theme`: `"ansi_dark"` by default, the
terminal's own 16 colors (`"ansi_light"` suits a light terminal better), or
a Pygments style name (`"monokai"` in dark, `"default"` in light).

Switch at runtime:

```python
session.set_theme("dark")                # live UI re-themes on next paint
session.set_theme("dark", repaint=True)  # also clears and re-prints the transcript
```

With `repaint=True`, markdown and code blocks re-render from source in the
new theme; output from `add_rich()` and raw ANSI keeps its original colors.
`session.styles` is the theme in use: to change it, make a new one with
`dataclasses.replace(session.styles, ...)` and pass it to `set_theme()`.

## Stability

From 0.5.0 on:

- **No breaking changes within a minor series.** Code written for 0.5.0
  runs on every 0.5.x release; patch releases fix bugs and can add things.
- **Breaking changes only in a new minor release** (0.6.0), each marked
  **Breaking** in the
  [changelog](https://github.com/shoom1/thinking-prompt/blob/main/CHANGELOG.md),
  with an upgrade note here.

The API is what `thinking_prompt` exports (its `__all__`), with the
parameters and attributes their docstrings document (what `help()` shows),
the fields of `ThinkingPromptStyles` among them. A dataclass's fields
(`ThinkingPromptStyles`, `ButtonConfig`, the form fields, `AppInfo`,
`Spinner`) are covered by name, and new ones can come between them: they're
passed by name, past a form field's `key` and `label`, a button's `text`
and a spinner's `frames`. It doesn't
cover private names (one leading `_`), the modules inside the package
(import from `thinking_prompt` itself), the prompt_toolkit style classes
the style fields are applied to (`to_style_dict()` lists them), or what's
inside `session.app`: that's prompt_toolkit's `Application`, and the
layout the session builds in it can change in any release. Three ways in
are covered: a key binding added to `session.app.key_bindings` works at
the prompt, while a handler runs and in a dialog;
`session.app.layout.get_buffer_by_name(DEFAULT_BUFFER)` is the input line
(see [Key Bindings](#key-bindings)); and `session.app.after_render` is
prompt_toolkit's event fired after each draw (see [Dialogs](#dialogs)).

The texts the session prints and draws (hints, labels, its error lines)
and the messages of the exceptions it raises aren't covered: match an
exception's type, not its message. The `thinking_prompt` logger is. A
0.5.x release doesn't raise the lowest version of a dependency or of
Python: that comes in a new minor release, as a breaking change does.

## Upgrading from 0.4

0.5 settles the API before the stability promise above. Renamed and
removed (coming from 0.3? Its notes are in the
[0.4 README](https://github.com/shoom1/thinking-prompt/blob/v0.4.1/README.md)):

| 0.4 | 0.5 |
|---|---|
| Python 3.9 | Python 3.10 or later |
| `prompt_toolkit 3.0.36` | `prompt_toolkit 3.0.39 or later` |
| `ThinkingPromptSession(max_thinking_height=N)` | `thinking_max_lines=N` |
| `ThinkingPromptSession(echo_thinking=...)` | `thinking_echo=...` |
| `ThinkingPromptSession(history_limit=N)` | `transcript_limit=N` |
| `box.finish(echo_to_console=...)`, `session.thinking(echo_to_console=...)` | `echo=...` |
| `add_to_history=` on `finish()` or `thinking()` | Drop it: `echo` alone decides (printed and kept for repaints, or neither) |
| A flag passed by position: `box.finish(False)` (0.4's `add_to_history`), `set_theme(theme, True)` | By name: `box.finish(echo=...)`, `set_theme(theme, repaint=True)` |
| Arguments of the wrong kind that 0.4 took: a flag given as `0`/`1` or a str (`thinking_echo="no"` turned echo on); a title that isn't a str (`set_title(None)`, a dialog's `title=None`, `ButtonConfig(style=None)`); `Spinner("abc")`; options, or a checklist's default, as a set or a generator; an option field without `options=`; a `history=` or `completer=` that isn't a prompt_toolkit `History` or `Completer` subclass; a dialog's `fields`, `buttons` or `values=` of the wrong kind | They raise `ValueError` or `TypeError`. Pass `True` or `False`; strs (`""` for no title; a box's `title=None` still means `thinking_title`); a list or tuple (`("|",)` for one spinner frame); prompt_toolkit's own classes |
| `add_error()`, `add_warning()`, `add_success()` given something that isn't text: `add_error(exc)` printed `str(exc)` | A str or formatted text (`add_error(str(exc))`): anything else raises `ValueError` |
| A dataclass field passed by position, past a form field's `key` and `label`, a button's `text` and a spinner's `frames`: `TextField("name", "Name", "Shown to others")`, `ButtonConfig("OK", "ok")`, `Spinner(frames, 0.2)`, `AppInfo("MyApp")` | By name: `description=...`, `result=...`, `interval=...`, `name=...`; every field of `AppInfo` and `ThinkingPromptStyles` |
| `box.get_content()` | `box.text` |
| `session.set_status(x)` | `session.status_text = x` (a Rich renderable too) |
| `session.add_message("system", x)` | `session.add_system(x)` |
| `session.add_message("assistant", x)` | `session.add_response(x)` |
| `session.add_message("user", x)`, `add_message("thinking", x)` | Drop it: the session echoes input and finished boxes itself |
| `session.choice_dialog(title, text, choices)`, one button per choice | `session.button_dialog(title, text, options)`. `choice_dialog()` is now the list that `dropdown_dialog()` was: a 0.4 call by position still runs, and shows a list |
| `session.dropdown_dialog(...)` | `session.choice_dialog(...)`: it draws a `ChoiceField` list, never a dropdown |
| `session.checklist_dialog(..., defaults=...)` | `default=...`, as in `ChecklistField(default=...)` |
| `TextField(edit_width=N)` | `width=N` |
| `Dialog(width=0)`, `Dialog(width=-1)` (or a subclass's `width`) | `width=None` (fit the content), `width="full"` |
| A field's `options`: the list you passed | A tuple of the field's own (`list(field.options)` for a list) |
| Options that aren't strs (`SelectField(..., options=[1, 2, 3])` returned the int), no options, an option listed twice, or a default that isn't an option (`values=` too) | Strs (`[str(n) for n in ...]`, and `int()` the value back), at least one, each once, and a default among them or `None`: the rest raise `ValueError` |
| An `AppInfo` changed after it's made (`app_info.welcome_message = ...`) | `AppInfo` is frozen, as `ButtonConfig` and the fields are: pass a callable `welcome_message`, called each time the banner prints (at start and at `clear()`) |
| `AppInfo` text that isn't a str (`version=1.0`), or a `welcome_message` that's a Rich object or formatted text itself | Strs (`version="1.0"`), and a str or a callable for `welcome_message` (`lambda: Panel(...)`) |
| `session.layout` | `session.app.layout` |
| `session.default_buffer` | `session.app.layout.get_buffer_by_name(DEFAULT_BUFFER)` (prompt_toolkit's, `from prompt_toolkit.enums import DEFAULT_BUFFER`; covered by [Stability](#stability)) |
| `expand_key="c-c"`, `"c-d"` or `"enter"` | Any other key: the session's own keys raise `ValueError` |
| `StreamingContent`, `ThinkingHeader` | Drop them: write with a box's methods; the header comes from `thinking_title`, `spinner` and `spinner_position` |
| `DEFAULT_STYLES` | `ThinkingPromptStyles.dark()`, the palette it held |
| The default theme, the dark palette | The terminal's own colors: `theme="dark"` keeps 0.4's look, and `ThinkingPromptStyles()` is now the terminal theme (`.dark()` is the dark palette) |
| `theme="auto"` | Drop it: the default follows the terminal |
| `styles.to_rich_theme_dict()` | Drop it: the session's Rich output uses its theme already |
| `rich_to_ansi(renderable)` | Drop it: a box's `append_rich()` and `set_line_rich()`, and the session's `add_rich()`, take Rich markup and renderables |
| `box.append_rich(x, theme=rich_theme)`, `box.set_line_rich(i, x, theme=rich_theme)` | Drop `theme=`: a box's Rich writes use the session's theme, as `add_rich()` does; style the renderable itself (`Text(x, style="green")`, `[green]…[/green]`) |
| `ThinkingPromptSession(editing_mode=...)` | Drop it: the keys are prompt_toolkit's default (Emacs) ones, which the dialogs and fields are built for |
| Ctrl+C at an idle prompt exits | Ctrl+C never exits (it clears the line): Ctrl+D exits, or your own `/exit` command |
| Ctrl+D while a handler runs: exits | Stop the handler with Ctrl+C first: Ctrl+D exits at an idle prompt |
| `session.exit()` in a handler cancels the handler at its next `await` | The handler runs to its end, then the session stops (Ctrl+C still cancels it). From anywhere else, `exit()` stops the session at once, as before |
| A dialog open when the session exits raises `asyncio.CancelledError` | `EOFError`, as `prompt_async()` raises it. A dialog the running handler awaits is cancelled with the handler, as before: the session stopping cancels it |
| Ctrl+C at a dialog cancelled the running handler or query (a dialog a background task showed stayed open) | It closes the dialog as Escape does: `show_dialog()` returns `escape_result`, from an `escapable=False` dialog too, and the handler goes on; a second Ctrl+C, at the prompt, stops it. Code after an `escapable=False` dialog must take its `escape_result` |
| A dialog took keys as soon as it opened (a sentence typed on as it opened could answer it), under the "Terminal too small" notice too, and Enter at the prompt right after it closed sent the line | It ignores the keys that answer it (Enter, Space, Escape, Ctrl+C, letters, digits) until it has been drawn and 0.4 s pass with no key, and Escape and Ctrl+C (and, inline, the number keys of its actions) for 0.4 s after a field edit; under the notice only Escape and Ctrl+C work; Enter at the prompt waits until the user types or 0.4 s pass. A test that types at a dialog waits for its first draw, then 0.5 s (see [Dialogs](#dialogs)) |
| Style field `history`, classes `history.*` (`history.user-message`, ...) | `transcript`, `transcript.*` (`transcript.user-message`, ...). The class names aren't covered by [Stability](#stability): style with the field |
| Style fields `radio_list`, `radio_selected`, `checkbox_list`, `checkbox_selected` (classes `radio-*`, `checkbox-*`) | Drop them: the dialog fields use the `field_*` styles |

`prompt_async()` reads input inside `async with session:` (see
[Your Own Loop](#your-own-loop)); outside it, it raises `RuntimeError`,
where it used to wait forever.

## Examples

See the `examples/` directory for complete demos:

- `basic.py` - Simple thinking box usage
- `demo.py` - Interactive demo with simulated AI thinking
- `streaming.py` - Character-by-character streaming
- `chat_demo.py` - Chat-style conversation loop
- `claude_chat.py` - Chat with Claude: its thinking streams into a box, its answer prints as markdown (needs `anthropic` and an API key)
- `clear_demo.py` - Clearing the screen and transcript with `session.clear()`
- `progress_demo.py` - Progress bar with callback
- `demo_progress_line.py` - In-place progress updates
- `demo_multi_box.py` - Multiple concurrent thinking boxes with task list
- `demo_messages_during_thinking.py` - Output messages during thinking
- `demo_animated_separator.py` - Different animation configurations
- `demo_task_progress.py` - Rich-styled task progress with in-place status updates
- `dialog_test.py` - Dialog system demo (yes/no, message, buttons, choice list)
- `settings_dialog_demo.py` - A settings dialog built from Dialog fields, box and inline
- `demo_showcase.py` - Feature showcase for demos and screenshots; dialogs start inline, `/inline` switches to boxes
- `demo.tape` - [VHS](https://github.com/charmbracelet/vhs) script that records the demo GIF above from `demo_showcase.py`: `vhs examples/demo.tape`
- `completer_demo.py` - Slash-command autocompletion (like Claude Code)
- `demo_themes.py` - Built-in themes and runtime theme switching
- `inline_dialogs.py` - Dialogs drawn inline under the prompt (and the same ones as boxes)
- `shell_jobs.py` - Shell commands as background jobs, each streaming into its own numbered box while you type the next; `/stop N` stops one, `rm` asks first
- `own_loop.py` - Your own input loop (`async with session`, `prompt_async()`, `query()`): lines typed during a reply queue up and run next; `/bg TEXT` runs a reply beside the next input

## License

MIT

# thinking-prompt

[![PyPI](https://img.shields.io/pypi/v/thinking-prompt)](https://pypi.org/project/thinking-prompt/)
[![Python](https://img.shields.io/pypi/pyversions/thinking-prompt)](https://pypi.org/project/thinking-prompt/)
[![CI](https://github.com/shoom1/thinking-prompt/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/shoom1/thinking-prompt/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/pypi/l/thinking-prompt)](https://github.com/shoom1/thinking-prompt/blob/main/LICENSE)

A prompt_toolkit extension that adds "thinking boxes" above the prompt, for
streaming what an AI model is thinking or doing as it happens. Use it for your
own agent CLI, or any CLI that runs long tasks: thinking boxes, dialogs and
form fields on a prompt that stays inline, in the terminal's scrollback.

![Demo](img/demo.gif)

## Features

- **Thinking boxes**: stream text into a box above the prompt as it arrives.
  It keeps the newest lines in view, Ctrl+T shows it all, and its content
  stays in the transcript when it ends.
- **Several at once**: boxes run side by side, each finished on its own,
  ordered by `order=`.
- **Animated header**: a spinner, and a title you can change while it runs.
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
Linux, macOS and Windows; the UI is tested by hand in macOS terminals.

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

> **Note — handler errors.** An exception in a handler is shown as
> `[ERROR] Handler error: KeyError: 'x'` and logged, with its traceback,
> to the `thinking_prompt` logger. The library adds no log output of its
> own; configure logging to see tracebacks — to a file, since stderr
> would draw over the UI:
> `logging.basicConfig(filename="app.log", level=logging.ERROR)`.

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

## Key Bindings

| Key | Action |
|-----|--------|
| Ctrl+T | Expand/collapse all thinking boxes (while one is open) |
| Ctrl+C | Stop: cancel the running handler (lines queued behind it are dropped); at an idle prompt, clear the line and end the boxes nobody else will (see [When a Box Ends](#when-a-box-ends)); while your own loop is busy outside `query()`, nothing (`Busy`). Never exits |
| Ctrl+D | Exit, at an empty, idle prompt: waiting for input, with no handler running (Ctrl+C stops one first) |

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

## API Reference

### ThinkingPromptSession

The main class for creating a thinking-enabled prompt session.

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

Every argument after `message` is keyword-only. Keys and the thinking
header are under [Session Options](#session-options). Options are checked
when they're passed (the session's here, a box's in `start_thinking()`, a
field's or a dialog's when it's made): one of the wrong kind (a count
that isn't an int, a flag that isn't `True` or `False`, text that isn't a
str), out of range, or not one of its choices raises `ValueError`. An
argument that isn't the kind of object it must be (a `Dialog` for
`show_dialog()`, a dialog's fields and `ButtonConfig`s, a mapping for
`values=`, a `Spinner`, an `AppInfo`, a theme name or
`ThinkingPromptStyles`, a prompt_toolkit `History` or `Completer` for
`history=` or `completer=`, a coroutine for `query()`, a function for a
handler or a callback) raises `TypeError`.
Options and a spinner's frames are a list or a tuple of strs: a set (its
order changes from run to run) or a generator raises `ValueError`.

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

To show text you already hold, pass a content callback instead. The box
re-reads it while it's drawn (every 0.1 s). You can read such a box
(`box.text` is what it shows), but writing to it raises `TypeError`. The
callback returns a str: one that returns anything else, or raises, shows
nothing, and its error is logged when it's first drawn, not at every
redraw (so is a callable `message` or `status_text` that doesn't return
text):

```python
status = {"line": "starting"}
box = session.start_thinking(lambda: status["line"], title="Watching")
status["line"] = "step 2"   # shown at the next poll
box.finish()
```

### When a Box Ends

A box's content is kept however it ends, echoed to the console as on a
normal finish:

- **Cancelled** (Ctrl+C, or the task that opened it is cancelled): the
  content, then one `Operation cancelled...` line after all the boxes that
  the cancel ended. A box of the running query (a handler, what `query()`
  runs, and the tasks they start) gets its line when the query ends, and
  only if the query ends cancelled (Ctrl+C, the app stopping): a cancel
  the query catches, a tool's time limit (`asyncio.timeout()`,
  `wait_for()`) say, or another task cancelling a job the query started
  and waits for, says nothing.
- **The handler raises**: the content, then the `[ERROR] Handler error: ...`
  line. A query's error is raised by `query()`, after the content.
- **Left open** by a task that returns (a handler, a query, a background
  task): finished as `box.finish()` would, as it returns.

A box belongs to the task that opened it. The session ends a box only when
nobody else will: its task has ended, it was opened outside asyncio (from a
thread), or the app's own task opened it (the task running the
`async with session:` block, or `run_async()`, e.g. for a startup status
box) and now waits for input. A box a live task is feeding is that task's
to end.

- **Its task ends:** the session finishes the boxes the task left open.
- **A handler or a query ends:** the session also finishes the boxes opened
  outside asyncio.
- **Ctrl+C at an idle prompt** (one waiting for input): the session ends
  the boxes nobody else will. If boxes that live tasks are feeding remain,
  the status bar says `Background work is running — Ctrl+D exits` until
  those boxes end or the next input is accepted.
- **Exit:** the last frame leaves out the boxes and the status bar. The
  boxes nobody else will end are echoed below it. A live task's box is
  echoed when the task finishes it, or else when the task ends
  (`asyncio.run` cancels leftover tasks at shutdown, so `Operation
  cancelled...` follows).

`box.is_finished` tells whether a box is done. Calling `finish()` again
returns the same text without echoing it twice. Writes to a finished box are
dropped, so `box.text` stays what `finish()` returned; the first one logs a
warning to the `thinking_prompt` logger. `session.is_thinking` is True while
any box is open, a background task's too, so it can be True at an idle
prompt.

Ctrl+T expands or collapses all open boxes together, and boxes start
collapsed again once the last one finishes.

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
`exit()`, and when stdin closes (its terminal closing, say); the block
then ends normally, as `run_async()` does. Stdin closing stops the app at
once, as `exit()` from outside the query does: a query still running is
cancelled, and queued lines are dropped. The session reads a terminal, not
piped input.

`query()` runs one input's work as the query Ctrl+C cancels. Boxes it
leaves open end with it. It returns the coroutine's result, or `None`
after Ctrl+C or the app stopping (once the app has stopped, the coroutine
isn't run), and lets its errors through. A loop that calls only `query()`,
never `prompt_async()`, should stop on that `None` (or once
`session.app.is_done`). Inside a query (or a handler),
`prompt_async()` asks a follow-up question. A task that runs beside the
input loop (a background job, a handler's task that outlives it) asks with
a dialog instead: the prompt's next line belongs to the loop, and a line
typed as a command shouldn't become an answer. `prompt_async()` raises
`RuntimeError` while another task waits there.

To tell a finished query from a cancelled one, have the coroutine return
a value (`None` then means cancelled), or do what depends on it finishing
after its own `await`s: a cancelled coroutine never gets there.
`examples/claude_chat.py` keeps a cancelled reply out of its history that
way.

Work your loop does itself, outside `query()`, keeps the session busy
too, and no key stops it: Enter, Ctrl+C and Ctrl+D say `Busy`, and the
boxes the loop opens stay its own. Run work you may need to stop (a
startup connection, say) with `query()`: Ctrl+C cancels it.

Keys typed before the app is up (while it imports and starts) are
typeahead, as in a shell: the terminal holds them, and the session reads
them first. Each line typed then is kept, and `prompt_async()` returns
them in order, whatever `input_while_busy` says; a Ctrl+D typed then ends
the loop once they're read (`prompt_async()` raises `EOFError`, and stops
the app as `exit()` does). Keys typed once the UI shows follow the rules
above and below.

A line typed while a query runs is refused by default (`Busy`). With
`ThinkingPromptSession(input_while_busy="queue")` it waits under the
prompt and runs next; Up on an empty prompt takes it back to edit, and
Ctrl+C drops the queued lines with the query it stops. The
queued lines take at most three rows: past that, the oldest two show
with a count of the rest (`… 5 more queued`). A
follow-up question takes the oldest queued line as its answer, as a
terminal's typed-ahead input would.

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

### Redraws

The screen is redrawn only when something changes, never on a timer, so an
idle prompt costs no CPU:

- Writes to a box (`append`, `set_line`, `set_title`, ...)
  redraw right away, from any thread; fast streams are capped at 30
  redraws a second.
- A spinner redraws at each frame (10 a second for the default) while its
  box is shown; `ThinkingPromptSession(spinner=None)` turns the spinner off.
- Text that can't say when it changes is re-read every 0.1 s while it's
  shown: a content callback passed to `start_thinking()`, and a prompt
  `message` or `status_text` given as a callable.
- When the terminal changes size, the session repaints once the size
  holds for 0.25 s: it clears the screen and scrollback and prints the
  transcript again, as `set_theme(repaint=True)` does. A narrower window
  re-wraps the UI's full-width rows, a shorter one pushes its top into
  scrollback, and a terminal that re-wraps as it widens (many do) joins
  rows back up, so the old frame can't be erased row by row. Shell
  output from before the session, anything printed outside it (plain
  `print()`) and entries `transcript_limit` dropped don't come back.

### Threads

The session runs on its asyncio event loop, and its calls belong there,
with two exceptions: a box's writes work from any thread, and so does
`session.exit()` (it stops the app on the loop). A worker thread
can stream into a box the loop opened (`append`, `set_line`, `clear`,
`append_rich`, `set_line_rich`, `set_title`) and read it (`text`,
`len(box)`, `is_finished`). Opening and finishing boxes, the `add_*`
methods, `status_text`, dialogs, `prompt_async()` and `query()` run on
the loop. Dialogs, `prompt_async()` and `query()`
awaited on a thread's own event loop raise `RuntimeError`: hand them to the
session's loop with `asyncio.run_coroutine_threadsafe(coro, loop)`.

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
`thinking_max_lines`). When content overflows, the
box keeps the **newest** rows under a `+N earlier lines... ctrl-t to
expand` hint, so a stream stays visibly live, even mid-paragraph: a line
longer than the box shows its end, and the hint counts it. A box with no
row to spare for the hint (one row, or a narrow terminal where the hint
wraps) shows just its newest rows. Ctrl+T expands the box to fit its content, up to
the space the terminal has. When the box finishes, the console echo keeps
what the box showed: the same end, cut to its rows at the terminal's
width, with `...` in place of the hint.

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

Run multiple boxes concurrently with independent lifecycles. Use `order` to control positioning (higher = closer to prompt).
The boxes share the rows above the prompt: on a short screen they shrink,
and the boxes that still don't fit are left off the top, farthest from the
prompt first, as if scrolled off the screen (the prompt and the status bar
always keep their rows). Keep the boxes open at once to what a terminal
shows.

```python
# Task list pinned near the prompt
tasks = session.start_thinking(title="Tasks", order=100, max_lines=10)
tasks.append_rich("[dim]  ○ Download[/dim]\n")
tasks.append_rich("[dim]  ○ Process[/dim]\n")
tasks.append_rich("[dim]  ○ Report[/dim]\n")

# Step 1: separate detail box appears above the task list
tasks.set_line_rich(0, "[bold cyan]  ⟳ Downloading…[/bold cyan]")
dl = session.start_thinking(title="Download", max_lines=2)
for pct in range(0, 101, 20):
    dl.set_line(0, f"  {pct}% complete")
    await asyncio.sleep(0.3)
dl.finish(echo=False)
tasks.set_line_rich(0, "[green]  ✓ Download[/green]")

# Step 2: another detail box
tasks.set_line_rich(1, "[bold cyan]  ⟳ Processing…[/bold cyan]")
proc = session.start_thinking(title="Process", max_lines=2)
for i in range(5):
    proc.set_line(0, f"  Batch {i+1}/5...")
    await asyncio.sleep(0.4)
proc.finish(echo=False)
tasks.set_line_rich(1, "[green]  ✓ Process[/green]")

# Finish task list
tasks.finish(echo=False)
```

### Rich/ANSI Content in Thinking Box

Use `append_rich()` and `set_line_rich()` for styled content with [Rich markup](https://rich.readthedocs.io/):

```python
async with session.thinking(title="Processing") as box:
    box.append_rich("[dim]  ○ Load data[/dim]\n")
    box.append_rich("[dim]  ○ Transform[/dim]\n")

    box.set_line_rich(0, "[bold cyan]  ⟳ Load data…[/bold cyan]")
    box.set_title("Loading")
    await asyncio.sleep(1)
    box.set_line_rich(0, "[green]  ✓ Load data[/green]")

    box.set_line_rich(1, "[bold cyan]  ⟳ Transform…[/bold cyan]")
    box.set_title("Transforming")
    await asyncio.sleep(1)
    box.set_line_rich(1, "[green]  ✓ Transform[/green]")
```

Markup keeps its whitespace, so the newline above ends each task's line, and
text wraps in the box like plain text. A Rich renderable such as a `Panel` or
`Table` is laid out at the terminal's width.

Output that's colored already (a tool's `--color=always`, `git log
--color`, `pytest --color=yes`) goes in a box made with
`content_format="ansi"`: its escape codes show as colors, not as text
(`^[[32mPASSED^[[0m`).

```python
async with session.thinking(title="pytest", content_format="ansi") as box:
    async for line in proc.stdout:
        box.append(line.decode(errors="replace"))
```

### Dynamic Titles & In-Place Updates

Use `set_title()` to change the thinking header and `set_line()` to update lines in place:

```python
async with session.thinking(title="Downloading") as box:
    box.append("Progress: 0%\n")
    for i in range(1, 101):
        box.set_line(-1, f"Progress: {i}%")
        box.set_title(f"Downloading {i}%")
        await asyncio.sleep(0.02)
```

`set_line()` and `set_line_rich()` replace one line, so their text must be one
line: a newline in it, or markup that renders to several lines (a `Panel`, a
`Table`), raises `ValueError`. Indices past the end add empty lines up to it.
Lines are numbered as `len(box)` counts them, so `-1` is the last line, and a
trailing newline ends a line rather than starting one. A negative index on an
empty box raises `IndexError`.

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
formatted text: `add_error(HTML("<b>disk</b> full"))` shows in the error
style with "disk" bold. For an exception, `add_error(str(exc))`.

`status_text` and the prompt's `message` are checked when set: a value
that isn't text (`status_text = 2`) raises `ValueError`.
`session.status_text` reads back what you set, a Rich renderable too. While
the session shows a hint in the status bar (`Busy — press Ctrl+C to
cancel`), it still reads your text; setting a status replaces the hint.

A link, in markdown or Rich's `[link=…]` markup, shows its text and then
its URL, `the docs (https://…)`. In the transcript, Rich lays it out with
the text: a URL that doesn't fit at the end of a line moves whole to the
next, for the terminal to open (one longer than a line is folded); a box
wraps it at its edge, as it does any text. A link whose text is its URL
shows it once, and one with no text its URL. A markdown table's links, and
a Rich Panel's or Table's, are listed under it, a line each, since a cell
cuts a long word. (A terminal hyperlink, OSC 8, would hide the URL where
the terminal doesn't support them.) The `markdown_link` style is a link's
text, and `markdown_link_url` its URL. Rich output, markdown and code reach the
terminal with no escapes but colors, and plain text with no control
characters but newlines and tabs, so text in them (a model's answer) can't
set the window title or the clipboard.

The session sometimes puts a hint in the status bar in place of your
status: `Busy — press Ctrl+C to cancel` when Enter (or Ctrl+D) is pressed
while a query runs; `Busy` alone when Enter, Ctrl+C or Ctrl+D is pressed
while your loop is busy outside `query()`, where Ctrl+C has no query to
cancel; `Nothing to stop — Ctrl+D exits` when Ctrl+C finds nothing to
stop; and `Background work is running — Ctrl+D exits` (see [When a Box
Ends](#when-a-box-ends)). Your status comes back
once the hint no longer applies; a status you set meanwhile replaces the
hint.

### Dialogs

Dialogs open over a running session: call them from an input handler,
inside `async with session:`, or from a task started while the session
runs. On a session that isn't running they raise `RuntimeError`. If the
session exits while a dialog is open, its last frame leaves the dialog
out, and awaiting it raises `EOFError`, as `prompt_async()` does. A dialog the running query (a handler, or what
`query()` runs) awaits, itself or through the tasks it awaits, is cancelled
with it instead: the session stopping cancels the query. A query Ctrl+C
already cancelled isn't cancelled again, so a dialog in its cleanup gets
`EOFError`. Your own loop catches it around a dialog the loop awaits, as
around `prompt_async()`.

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
what happens: `set_result(...)` or `cancel()` closes the dialog, doing
nothing keeps it open (e.g. while input is invalid). Once a show has its
result, a press read before it comes down does nothing, and `set_result()`
answers the show that's open when it's called:
work a button starts in a task (a slow check) that can finish after the
dialog closed would answer its next show, so make that a new `Dialog` each
time. One show at a time, too: a dialog open in one session can't be shown
in another. For a form, give the
dialog `fields` and read what they hold with `dialog.values`; for other
content, pass any prompt_toolkit container as `body`, or subclass `Dialog`
and override `build_body()` / `get_buttons()`:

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
`escape_result`). To require a button press instead, pass
`escapable=False` to `Dialog(...)`, or set `escapable = False` on a
subclass.

Nobody answers a dialog they haven't seen. It takes no keys until it has
been drawn, and keys still on their way when it opened (an Escape pressed
at the prompt) are dropped. While the typing that was going on when it
opened goes on (keys under 0.4 s apart, the Enter that sent the line and
the dropped keys among them), it drops the keys that answer (Enter, Space,
Escape, letters, digits) and takes the ones that move (the arrows, Tab): a
sentence typed on as an approval opens doesn't press its buttons, and the
first key after a pause does, where the user moved to. Escape with an
arrow read together (Alt+arrow) is ignored; Escape with a letter closes the
dialog.

A headless test that types at a dialog waits for it to be drawn, and
types 0.4 s after the line that opened it.

A `Dialog` has no buttons unless you give it some, and it needs something
to take keyboard focus: at least one button, fields, or a focusable body (e.g. a
`TextArea`, closed with Escape). Otherwise `show_dialog()` raises
`ValueError`. Other options: `escape_result`, `escapable`, `width` (box
only: columns, or `"full"`; never fewer than the buttons take in one row,
where the terminal has the columns), `max_height`, `fields`,
`align_values`.

**A box's buttons** are as wide as their labels need (12 columns at
least), in one row under the body. When the terminal is too narrow for
that row, they wrap onto as many rows as they need, in order; ←→ go
through them in that order, across rows, and Tab as ever. A label wider
than the box is cut with `…` (two long ones alike at the start, such as
paths in one folder, can then look the same: `choice_dialog()`'s list
suits long options better).

**Where a box sits.** Under the prompt, above the status bar: where an inline
dialog would be. When the rest of the screen takes rows (a thinking box, a
longer prompt), the box shares them as an inline dialog does: it takes the
rows it gets and scrolls the rest. Only when those are fewer than its title, one row and its buttons
need is it centered over the screen.

**Long content scrolls.** A dialog is never taller than the terminal (less
the prompt's rows), nor than `max_height` rows if you pass it — counting the
whole dialog: title, borders, buttons, hint. (A box is at least its frame,
one body row and its buttons' rows tall, whatever `max_height` says.) What doesn't fit scrolls: the
body, text and fields alike, scrolls as one (with one scrollbar in a box)
and follows the cursor, the buttons under it. ↑↓ read what's around the
fields on the way: on the first field, ↑ scrolls up through the text above
it a line at a time, and ↓ back down to it before moving on; a field further
away than the rows shown is reached a line at a time too, so nothing between
is skipped. A prompt_toolkit widget in a `body` (a `RadioList`, a `TextArea`)
keeps its own arrow keys; past its first and last lines they read the text
around it the same way. Such a widget scrolls with the rest of the body, on
its scrollbar: its own scrollbar shows only while it has something to
scroll itself (alone in a dialog too short for it). Any
other key brings the cursor back into view. PgUp/PgDn page, where the
keyboard has them. Every helper takes `max_height=`.

**Small terminals.** A box dialog that can't fit the terminal at all
(narrower than a 12-column button or a fixed-width widget in its body, or
shorter than its frame, buttons and one body row) shows a short notice in
its place, with the size it needs. Keys still
reach the hidden dialog: Esc cancels it and Enter presses its focused button. It comes back as soon as the
terminal is big enough.

**Upgrading from 0.3:** `DialogConfig` and `BaseDialog` were removed.

| 0.3 | 0.4 |
|---|---|
| `DialogConfig(title, body, buttons, ...)` | `Dialog(title, body, buttons, ...)` |
| `class MyDialog(BaseDialog)` | `class MyDialog(Dialog)` |
| `get_buttons()` returning `("OK", handler)` | `ButtonConfig("OK", handler=handler)` |
| `escape_result = _UNSET` | `escapable = False` |
| `BaseDialog` subclass relying on its default OK button | `buttons = (ButtonConfig("OK"),)` |
| `Dialog(height=N)` | `max_height=N`: the dialog sizes to its content, up to N rows |
| `top` on a dialog subclass | Drop it: a box sits under the prompt, where an inline dialog would (a subclass's `top` attribute is ignored) |
| `SettingsDialog(title, items, ...)`, `show_settings_dialog(title, items, ...)` | `Dialog(title, fields=items, buttons=..., width=60)`: see Form fields |
| `SettingsItem`, `InlineSelectItem`, `DropdownItem`, `CheckboxItem`, `TextItem` | `Field`, `SelectField`, `DropdownField`, `CheckboxField`, `TextField` (frozen; same attributes) |
| A settings dialog's changed-values result | Compare `dialog.values` with your config, or `config.update(values)` |
| `can_cancel=False` | One Done button and `escapable=False` |
| Ctrl+S in a settings dialog | Removed: Tab (or ↓ inline) to the Save button |

### Inline dialogs

Any dialog can also be drawn inline: rows under the prompt, above the status
bar, in the rows a box dialog would take, but laid out as plain rows instead of a bordered box. Its buttons become a numbered list:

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
highlighted action, 1–9 run an action directly, Esc closes an escapable
dialog. Fields are edited in place: ←→ change a selector, Enter opens a
dropdown's menu, Space toggles a checkbox, Enter edits a text field.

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

A body that doesn't fit scrolls with ↑↓ (and PgUp/PgDn), and the hint line
says so while it overflows; the actions stay under it. A form's rows, and
the actions, each scroll within 12 rows, following the cursor, unless
`max_height` says otherwise (a text body takes the rows the terminal has).
`width` applies to box dialogs only.

Dialogs need a running session; to ask something before
`run_async()` starts or after it ends, use prompt_toolkit's own `choice()`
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
shows any value as its text (a port number, say), and once the user has
edited it (Enter on its row, then Enter to keep, even unchanged) it comes
back as a `str`: convert it where you store it. Each show starts
afresh from `values=` (read again then) or the defaults, so a dialog can be
kept and shown again: it picks up what Save put in `config`, and an edit the
user cancelled is gone. Fields are frozen, so a list of them can be a
subclass's `fields` class attribute (`MySettings(values=config)`). Keys must
be unique.

| Field | Shows | Keys |
|---|---|---|
| `DropdownField` | The value with `▼`; Enter opens a menu of the options under it, in a box and inline | Enter (or Space) to open, ↑↓ to choose, Enter to keep, Escape to put the old value back |
| `SelectField` | A `◀ value ▶` selector | ←→ (or Space) to step through the options |
| `TextField` | Text, edited in place (`password=True` shows dots) | Enter to edit, Enter/Escape to keep/drop the edit |
| `CheckboxField` | `true` / `false` | Space, Enter or ←→ to toggle |
| `ChecklistField` | One `[x]` option per line; value: the checked ones, in option order | ↑↓ between options, Space/Enter to toggle |
| `RadioField` | One `(•)` option per line; value: the picked one | ↑↓ between options, Space/Enter to pick |
| `ChoiceField` | A radio list that looks like prompt_toolkit's `choice()`, with no marks: the pick in the accent color (bold), the cursor a `❯` that, unlike `choice()`'s, doesn't pick; value: the picked one | ↑↓ between options, Space/Enter to pick. As a dialog's only field (with nothing in the body taking focus), Enter also presses the first button, or with no buttons closes the dialog with the pick |

Every field takes `key`, `label`, `description` and `default`. A check,
radio or choice list with no label and no description shows just its options.
A field keeps its `options` (and a checklist its `default`, a sequence of
options: `()` for none) as a tuple of its own, so changing the list you
passed doesn't change the field. Options are strs, at least one, each
listed once, and a default is one of them (or `None`): anything else raises
`ValueError` when the field is made, and so do a `key`, `label` or
`description` that isn't a str. `button_dialog()`, `choice_dialog()` and
`checklist_dialog()` check their options and default the same way, as
`Dialog` its `title` (a str) and `body` (text or a container; formatted
text with a style prompt_toolkit can't use, such as an ANSI color over
255, raises `ValueError` as in `add_response()`), and `ButtonConfig` its
`text` and `style`. A button's `style` is a prompt_toolkit style string
(`"bg:ansired fg:ansiwhite bold"`, not Rich's `"bright_red"`): one
prompt_toolkit can't use raises `ValueError` when the button is made
(`dim` needs prompt_toolkit 3.0.52 or later). In a
box it colors the button in every theme, focused or not, and focus swaps
its colors (reverse video): that Delete is white on red, and red on white
when focused. Give it both colors: a text color alone is drawn on the
theme's button color (`fg:ansired` is red on gray in the dark theme, hard
to read either way). Inline, it colors the action's row, and the `❯`
shows focus. A `Dialog` subclass's own
`title`, `body`, `buttons` and `escapable` (class attributes, or
properties), and
attributes set after a dialog is made, are checked when it's shown; a
subclass's own `fields` when it's made too, since the form is built from
them then. A callable body whose result isn't text draws nothing (logged
once), as a callable `status_text` does.

**Keys:** in a box, ↑↓ move a row at a time and Tab / Shift+Tab a field at a
time (Tab on to the buttons after the last field, Shift+Tab from the buttons
back to it; a radio or choice list is always entered at its picked option).
Inline, one cursor walks the rows and the actions.

**Aligning values:** values start two columns after the longest label or
description (`align_values="labels"`, the default), so descriptions don't run
under them; a description too long to leave room for the widest value still
does. Check, radio and choice lists, whose labels and descriptions sit on
rows of their own, don't count. `align_values="right"` puts values at the row's
right edge, and a number starts them at that column, cutting longer labels with
`…`.
When a row is short of width, its label is cut first (down to 3 columns), then
a dropdown or text field gives up its padding, and only then is the value
itself cut with `…`. A box with no `width` is as wide as its fields' rows.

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
`Spinner(("◐", "◓", "◑", "◒"), interval=0.15)`. The frames are a list or a
tuple of strs; one frame (`("●",)`) makes a static mark.

**Upgrading from 0.3:** full screen (Ctrl+E with
`AppInfo(fullscreen_enabled=True)`) was removed: drop `fullscreen_enabled=`
and `fullscreen_key=`. `switch_to_fullscreen()`, `switch_to_prompt()` and
`is_fullscreen` are gone too. Ctrl+T shows thinking boxes in full, and the
terminal's own scrollback holds the transcript.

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
prints, returning a string, a Rich renderable or formatted text (HTML,
ANSI, FormattedText). Leave `app_info` out for no banner. An empty message
(`""`, or a callable returning `""` or `None`) prints nothing. `name` and
`version` are strs: anything else raises `ValueError`.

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
terminal (or `dark` on a light one) is hard to read. `NO_COLOR` drops the
colors of any theme; selections, the focused button and scrollbar thumbs
then show in reverse video, as they do in `mono`.

Custom themes are `ThinkingPromptStyles` instances (`theme=` accepts them
too). All element styles derive from the `color_*` tokens, so overriding
tokens restyles the whole UI consistently. An empty token (`""`) is the
terminal's own color, in dialogs and menus too. A selection (the current
completion, a dropdown's pick) shows `color_accent` on `color_bg_selected`,
and the focused button `color_accent_button` behind its label (white or
black, whichever reads better on it); with those empty, both show in
reverse video. A box button with its own `ButtonConfig` style keeps its
colors when focused, swapped. Derivation happens at render time, so
tweaking a built-in theme works too:

```python
import dataclasses
from thinking_prompt import ThinkingPromptStyles

styles = dataclasses.replace(ThinkingPromptStyles.light(), color_accent="#c2410c")
session = ThinkingPromptSession(theme=styles)
```

Element fields you set explicitly (e.g. `error_message="fg:ansired bold"`,
in prompt_toolkit's style format) win over the tokens;
`styles.to_style_dict()` shows the resolved result. The `markdown_*` fields
are Rich style strings (`markdown_link="bold red on white"`), since Rich
draws markdown: Rich's `red` is the terminal's red, prompt_toolkit's is
`#ff0000`. A field the session can't use (a style neither can parse, a
`color_depth` that isn't a `ColorDepth` or `None`, a `code_theme` that
isn't a str) raises `ValueError` naming it when the session takes the
theme (`theme=`, `set_theme()`).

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

`session.styles` is the theme in use: the instance you passed (not a
copy), or the built-in one. Changing a field on it shows nothing until
`session.set_theme(session.styles)`; to tweak the theme, make a new one
with `dataclasses.replace(session.styles, ...)` and pass it to
`set_theme()`.

`NO_COLOR` (non-empty, checked at startup — see no-color.org) forces
colorless rendering regardless of theme, while keeping bold/italic.

**Upgrading from 0.3:** style settings that did nothing were removed.

| 0.3 | 0.4 |
|---|---|
| `ThinkingPromptSession(styles=s)` | `ThinkingPromptSession(theme=s)` |
| `SettingsDialog(..., styles=...)` | Removed with the settings dialog (see Form fields). |
| `setting_*` style fields (`setting_label`, `setting_value_true`, ...) | `field_*` (`field_label`, `field_value_true`, ...); the `setting-*` classes are `field-*` |
| `assistant_prefix`, `select_value`, `user_separator` | Removed: no component drew with them. |
| `checkbox_mark` (styled nothing) | Now styles the `[x]` / `(•)` marks of check and radio lists. |

Bound transcript growth for long sessions:

```python
session = ThinkingPromptSession(transcript_limit=1000)  # max transcript entries
```

The transcript is unbounded by default. A repaint (a resize that settles,
`set_theme(repaint=True)`) prints it all again, and renders each markdown
answer again when the width changed: about 2 ms an answer, so 1,000 hold
the UI for about 2 s. A limit keeps that short, and the entries past it
don't come back after a repaint.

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
layout the session builds in it can change in any release. Two ways in
are covered: a key binding added to `session.app.key_bindings` works at
the prompt, while a handler runs and in a dialog, and
`session.app.layout.get_buffer_by_name(DEFAULT_BUFFER)` is the input line
(see [Key Bindings](#key-bindings)).

The texts the session prints and draws (hints, labels, its error lines)
and the messages of the exceptions it raises aren't covered: match an
exception's type, not its message. The `thinking_prompt` logger is. A
0.5.x release doesn't raise the lowest version of a dependency or of
Python: that comes in a new minor release, as a breaking change does.

## Upgrading from 0.4

0.5 settles the API before the stability promise above. Renamed and
removed:

| 0.4 | 0.5 |
|---|---|
| Python 3.9 | Python 3.10 or later |
| `ThinkingPromptSession(max_thinking_height=N)` | `thinking_max_lines=N` |
| `ThinkingPromptSession(echo_thinking=...)` | `thinking_echo=...` |
| `ThinkingPromptSession(history_limit=N)` | `transcript_limit=N` |
| `box.finish(echo_to_console=...)`, `session.thinking(echo_to_console=...)` | `echo=...` |
| `add_to_history=` on `finish()` or `thinking()` | Drop it: `echo` alone decides (printed and kept for repaints, or neither) |
| A flag passed by position: `box.finish(False)` (0.4's `add_to_history`), `set_theme(theme, True)` | By name: `box.finish(echo=...)`, `set_theme(theme, repaint=True)` |
| A flag given as `0`/`1` or a str (`thinking_echo="no"` turned echo on) | `True` or `False`: anything else raises `ValueError` |
| A dialog `title` that isn't a str (`HTML(...)` showed in a box, not inline), `title=None`, `ButtonConfig(style=None)` | A str (`""` for none): anything else raises `ValueError` |
| `add_error()`, `add_warning()`, `add_success()` given something that isn't text: `add_error(exc)` printed `str(exc)` (`HTML(...)`, which printed its repr, is now shown formatted) | A str or formatted text (`add_error(str(exc))`): anything else raises `ValueError` |
| A box title that isn't a str (`thinking_title=`, `title=`, `set_title()`): `set_title(None)` cleared it | A str (`""` for none; `title=None` still means the session's `thinking_title`): anything else raises `ValueError` |
| `Spinner("abc")` (three frames), or frames that aren't strs | A list or tuple of strs (`("|",)` for one frame): anything else raises `ValueError` |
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
| Options, or a checklist's default, as a set or a generator | A list or a tuple (`sorted(options)` for a set): the rest raise `ValueError` |
| An option field without `options=` (`SelectField("k", "Level")` drew no options; `ChoiceField` raised `ValueError`) | `options=` is required: leaving it out raises `TypeError` |
| An `AppInfo` changed after it's made (`app_info.welcome_message = ...`) | `AppInfo` is frozen, as `ButtonConfig` and the fields are: pass a callable `welcome_message`, called each time the banner prints (at start and at `clear()`) |
| A `history=` or `completer=` that isn't a prompt_toolkit `History` or `Completer` (an object with their methods) | A subclass of them (`prompt_toolkit.history.History`, `prompt_toolkit.completion.Completer`): anything else raises `TypeError` |
| `AppInfo` text that isn't a str (`version=1.0`; `name=HTML(...)` showed its repr), or a `welcome_message` that's a Rich object or formatted text itself | Strs (`version="1.0"`), and a str or a callable for `welcome_message` (`lambda: Panel(...)`; it may return formatted text now): anything else raises `ValueError` |
| A dialog's `fields` or `buttons` that aren't a list or tuple of fields or `ButtonConfig`s, or `values=` that isn't a mapping (`values=[("k", 1)]` was ignored) | Raise `TypeError` when the dialog is made, or when it's shown for one set after |
| `session.layout` | `session.app.layout` |
| `session.default_buffer` | `session.app.layout.get_buffer_by_name(DEFAULT_BUFFER)` (prompt_toolkit's, `from prompt_toolkit.enums import DEFAULT_BUFFER`; covered by [Stability](#stability)) |
| `expand_key="c-c"`, `"c-d"` or `"enter"` (with `"c-c"`, Ctrl+C expanded a box instead of stopping the query) | Any other key: the session's own keys raise `ValueError` |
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

#!/usr/bin/env python3
"""
Run shell commands as background jobs, each streaming its output into its
own numbered thinking box while the prompt takes the next command.

    python examples/shell_jobs.py

Try `ping -c 20 127.0.0.1`, then another command while it runs. `/stop 1`
stops job 1, and `rm ...` asks first. Ctrl+C at the prompt leaves the jobs
running; Ctrl+D exits and stops them. Ctrl+T shows all of the output.
"""
import asyncio
import contextlib
import itertools
import os
import signal
import sys

from thinking_prompt import AppInfo, ThinkingPromptSession


async def stop(proc: asyncio.subprocess.Process) -> None:
    """Stop a job's shell and every command it started (a pipeline's, a
    script's children), then wait for it: killing the shell alone left
    them running, still writing after the demo exited."""
    if proc.returncode is None:
        if sys.platform == "win32":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            # The job's own process group (start_new_session below).
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    await proc.wait()


async def main() -> None:
    # The demo owns its jobs: each runs in its own task, which feeds its box.
    jobs: dict[int, asyncio.Task[None]] = {}
    numbers = itertools.count(1)
    session = ThinkingPromptSession(
        app_info=AppInfo(name="Shell jobs", welcome_message="Commands run as background jobs."),
        message="$ ",
        status_text=lambda: f"{len(jobs)} running | /stop N stops one | Ctrl+D: exit",
    )

    async def run_job(n: int, command: str) -> None:
        # No stdin: the prompt reads the keyboard, so a job mustn't.
        proc = await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # A process group of its own, which stop() ends whole.
            start_new_session=sys.platform != "win32",
        )
        assert proc.stdout is not None
        try:
            # The box belongs to this task: it stays open after the handler
            # that started the job returns, and Ctrl+C at the prompt leaves it.
            async with session.thinking(title=f"[{n}] {command}") as box:
                async for line in proc.stdout:
                    box.append(line.decode(errors="replace"))
            code = await proc.wait()
        except asyncio.CancelledError:  # /stop, or the demo exiting
            await stop(proc)
            raise
        report = session.add_success if code == 0 else session.add_error
        report(f"[{n}] {command}: exit {code}")

    def report(n: int, job: asyncio.Task[None]) -> None:
        # A job's error has nowhere else to go: its box ends as if it had
        # finished, and asyncio says nothing until the demo exits.
        if not job.cancelled() and job.exception() is not None:
            session.add_error(f"[{n}] failed: {job.exception()!r}")

    @session.on_input
    async def handle(text: str) -> None:
        command = text.strip()
        if command.startswith("/stop"):
            args = command.split()[1:]
            if not args:
                session.add_warning("Usage: /stop N")
            for arg in args:
                job = jobs.get(int(arg)) if arg.isdigit() else None
                if job is None:
                    session.add_warning(f"No job {arg}.")
                else:
                    job.cancel()
        elif command.split()[:1] == ["rm"] and not await session.yes_no_dialog(
            "Run it?", command
        ):
            session.add_warning("Not run.")
        elif command:
            n = next(numbers)
            jobs[n] = asyncio.create_task(run_job(n, command))
            jobs[n].add_done_callback(lambda _: jobs.pop(n))
            jobs[n].add_done_callback(lambda job: report(n, job))

    await session.run_async()
    # The jobs are the demo's to stop: stop the ones still running.
    running = list(jobs.values())
    for job in running:
        job.cancel()
    await asyncio.gather(*running, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
